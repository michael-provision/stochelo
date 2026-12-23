import Stochelo.WireV2

namespace Stochelo.Wave16ForkPoolAsync

/-!
# Wave 16 Branch 1 Specifications: Fork Safety, Async Pool Lifecycle, and 6 Async QuerySet Methods

Formal specifications inside `namespace Stochelo.Wave16ForkPoolAsync`:
1. PID-gated fork isolation for Rust pools, Tokio runtime slots, and direct PG/SQLite sessions:
   a child PID never reuses inherited parent handles and never sends Terminate bytes on
   parent sockets during access, reset, or drop.
2. Configurable async PostgreSQL pool lifecycle invariants:
   strict capacity bound (`inUse <= maxSize`), idle-timeout and max-lifetime eviction
   ensuring no stale or closed connection is ever returned by checkout, and bounded
   acquire timeout accounting when permits are exhausted.
3. Routing soundness for the remaining 6 async QuerySet methods (`__aiter__`, `aiterator`,
   `ain_bulk`, `aearliest`, `alatest`, `acontains`): argument validation precedence,
   cache semantics (`__aiter__` and `acontains` honor `_result_cache`, while `aiterator`
   bypasses it), and transaction / prefetch / custom-override fallback guards.
-/

/-! ### Part 1: PID-Gated Fork Isolation -/

structure PidPoolState (Handle : Type) where
  ownerPid : Nat
  liveHandles : List Handle
  parentSocketTerminated : Bool
  deriving DecidableEq, Repr

def accessPidPool {Handle : Type} (st : PidPoolState Handle) (currentPid : Nat) :
    PidPoolState Handle :=
  if st.ownerPid == currentPid then
    st
  else
    { ownerPid := currentPid
      liveHandles := []
      parentSocketTerminated := st.parentSocketTerminated }

inductive SessionForkError where
  | forkedPidMismatch (ownerPid currentPid : Nat)
  | closed
  deriving DecidableEq, Repr

structure PidSessionState where
  ownerPid : Nat
  handleOpen : Bool
  parentSocketTerminated : Bool
  deriving DecidableEq, Repr

def useSession (sess : PidSessionState) (currentPid : Nat) :
    Except SessionForkError PidSessionState × PidSessionState :=
  if sess.ownerPid == currentPid then
    if sess.handleOpen then
      (.ok sess, sess)
    else
      (.error .closed, sess)
  else
    let discarded : PidSessionState :=
      { ownerPid := sess.ownerPid
        handleOpen := false
        parentSocketTerminated := sess.parentSocketTerminated }
    (.error (.forkedPidMismatch sess.ownerPid currentPid), discarded)

def dropSession (sess : PidSessionState) (currentPid : Nat) : PidSessionState :=
  if sess.ownerPid == currentPid then
    { sess with handleOpen := false }
  else
    { ownerPid := sess.ownerPid
      handleOpen := false
      parentSocketTerminated := sess.parentSocketTerminated }

/-! ### Part 2: Configurable Async Pool Lifecycle and Eviction -/

structure PoolConfig where
  maxSize : Nat
  idleTimeout : Option Nat
  maxLifetime : Option Nat
  acquireTimeout : Option Nat
  deriving DecidableEq, Repr

def validPositiveOpt : Option Nat → Bool
  | none => true
  | some n => decide (n ≥ 1)

def validPoolConfig (cfg : PoolConfig) : Bool :=
  decide (cfg.maxSize ≥ 1) &&
    validPositiveOpt cfg.idleTimeout &&
    validPositiveOpt cfg.maxLifetime &&
    validPositiveOpt cfg.acquireTimeout

structure PoolConn where
  connId : Nat
  createdAt : Nat
  lastUsedAt : Nat
  closed : Bool
  deriving DecidableEq, Repr

def isLifetimeExpired (cfg : PoolConfig) (conn : PoolConn) (now : Nat) : Bool :=
  match cfg.maxLifetime with
  | none => false
  | some limit => decide (now - conn.createdAt ≥ limit)

def isIdleExpired (cfg : PoolConfig) (conn : PoolConn) (now : Nat) : Bool :=
  match cfg.idleTimeout with
  | none => false
  | some limit => decide (now - conn.lastUsedAt ≥ limit)

def isStaleConn (cfg : PoolConfig) (conn : PoolConn) (now : Nat) : Bool :=
  conn.closed || isLifetimeExpired cfg conn now || isIdleExpired cfg conn now

def checkoutIdle (cfg : PoolConfig) (now : Nat) :
    List PoolConn → Option PoolConn × List PoolConn × Nat × Nat
  | [] => (none, [], 0, 0)
  | c :: rest =>
    if c.closed then
      checkoutIdle cfg now rest
    else if isLifetimeExpired cfg c now then
      let (res, rem, idleEv, lifeEv) := checkoutIdle cfg now rest
      (res, rem, idleEv, lifeEv + 1)
    else if isIdleExpired cfg c now then
      let (res, rem, idleEv, lifeEv) := checkoutIdle cfg now rest
      (res, rem, idleEv + 1, lifeEv)
    else
      (some { c with lastUsedAt := now }, rest, 0, 0)

structure PoolState where
  cfg : PoolConfig
  inUse : Nat
  idle : List PoolConn
  nextConnId : Nat
  totalConnects : Nat
  totalCheckouts : Nat
  totalIdleEvictions : Nat
  totalLifetimeEvictions : Nat
  totalAcquireTimeouts : Nat
  deriving DecidableEq, Repr

inductive AcquireError where
  | acquireTimeout
  deriving DecidableEq, Repr

def acquireAndCheckout (st : PoolState) (now : Nat) :
    Except AcquireError (PoolConn × PoolState) × PoolState :=
  if st.inUse < st.cfg.maxSize then
    let (picked, remIdle, idleEv, lifeEv) := checkoutIdle st.cfg now st.idle
    match picked with
    | some conn =>
      let st' : PoolState :=
        { st with
          inUse := st.inUse + 1
          idle := remIdle
          totalCheckouts := st.totalCheckouts + 1
          totalIdleEvictions := st.totalIdleEvictions + idleEv
          totalLifetimeEvictions := st.totalLifetimeEvictions + lifeEv }
      (.ok (conn, st'), st')
    | none =>
      let fresh : PoolConn :=
        { connId := st.nextConnId
          createdAt := now
          lastUsedAt := now
          closed := false }
      let st' : PoolState :=
        { st with
          inUse := st.inUse + 1
          idle := remIdle
          nextConnId := st.nextConnId + 1
          totalConnects := st.totalConnects + 1
          totalCheckouts := st.totalCheckouts + 1
          totalIdleEvictions := st.totalIdleEvictions + idleEv
          totalLifetimeEvictions := st.totalLifetimeEvictions + lifeEv }
      (.ok (fresh, st'), st')
  else
    let st' : PoolState :=
      { st with totalAcquireTimeouts := st.totalAcquireTimeouts + 1 }
    (.error .acquireTimeout, st')

def checkin (st : PoolState) (conn : PoolConn) (now : Nat) : PoolState :=
  let nextInUse := st.inUse - 1
  if conn.closed then
    { st with inUse := nextInUse }
  else if isLifetimeExpired st.cfg conn now then
    { st with
      inUse := nextInUse
      totalLifetimeEvictions := st.totalLifetimeEvictions + 1 }
  else if st.idle.length < st.cfg.maxSize then
    { st with
      inUse := nextInUse
      idle := { conn with lastUsedAt := now } :: st.idle }
  else
    { st with inUse := nextInUse }

/-! ### Part 3: Routing Soundness for 6 Async QuerySet Methods -/

inductive AsyncQsMethod where
  | aiter
  | aiterator
  | ainBulk
  | aearliest
  | alatest
  | acontains
  deriving DecidableEq, Repr

inductive AsyncExecRoute where
  | validationError
  | cachedMemory
  | nativeAsyncPool
  | djangoFallback
  deriving DecidableEq, Repr

structure AsyncMethodGuards where
  directDriverEnabled : Bool
  isPostgres : Bool
  autocommit : Bool
  inAtomicBlock : Bool
  debugOrWrapped : Bool
  standardQsMethod : Bool
  supportedPlanAndTypes : Bool
  hasPrefetchRelated : Bool
  validMethodArgs : Bool
  hasResultCache : Bool
  deriving DecidableEq, Repr

def usesResultCache : AsyncQsMethod → Bool
  | .aiter => true
  | .acontains => true
  | .aiterator => false
  | .ainBulk => false
  | .aearliest => false
  | .alatest => false

def poolGuardsHold (g : AsyncMethodGuards) : Bool :=
  g.directDriverEnabled &&
    g.isPostgres &&
    g.autocommit &&
    !g.inAtomicBlock &&
    !g.debugOrWrapped &&
    g.standardQsMethod &&
    g.supportedPlanAndTypes &&
    !g.hasPrefetchRelated

def routeAsyncMethod (m : AsyncQsMethod) (g : AsyncMethodGuards) : AsyncExecRoute :=
  if !g.validMethodArgs then
    .validationError
  else if usesResultCache m && g.hasResultCache then
    .cachedMemory
  else if poolGuardsHold g then
    .nativeAsyncPool
  else
    .djangoFallback

end Stochelo.Wave16ForkPoolAsync
