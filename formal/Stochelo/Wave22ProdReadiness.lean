namespace Stochelo.Wave22ProdReadiness

/-!
# Wave 22 Production Readiness Formal Specifications

Executable formal models for Wave 22 production hardening invariants:
1. Bounded prepared-statement LRU cache (`StmtLruCache`): strict capacity bound
   for all capacities including `cap = 0`, eviction restricted to full-cache
   misses on previously prepared keys, and full DDL invalidation reset.
2. Bounded fork-safe synchronous connection pool (`PoolState`): PID-gated fork
   isolation, health and lifetime/idle expiry checks on checkout, capacity bound
   preservation (`inUse + idle.length <= maxSize`) on acquire and release, and
   discard of unhealthy, expired, or unreset-transaction connections.
3. Fail-open read safety and circuit breaker (`dispatchOutcome`): semantic
   user/database errors always propagate, writes never retry on stock Django
   after entering native execution, internal read errors recover via stock
   Django while tracking consecutive failures to trip the circuit breaker, and
   the runtime kill switch always bypasses native execution.
-/

/-! ### Part 1: Bounded Prepared-Statement LRU Cache -/

abbrev StmtKey := Nat

structure StmtLruCache where
  cap : Nat
  entries : List StmtKey
  deriving DecidableEq, Repr

def removeKey (k : StmtKey) (xs : List StmtKey) : List StmtKey :=
  xs.filter (fun x => x != k)

def popLast : List StmtKey → List StmtKey × Option StmtKey
  | [] => ([], none)
  | [x] => ([], some x)
  | x :: xs =>
    let (init, last) := popLast xs
    (x :: init, last)

def lruLookup (c : StmtLruCache) (k : StmtKey) : Bool × StmtLruCache :=
  if c.entries.contains k then
    (true, { c with entries := k :: removeKey k c.entries })
  else
    (false, c)

def lruInsert (c : StmtLruCache) (k : StmtKey) : StmtLruCache × Option StmtKey :=
  if c.cap == 0 then
    ({ c with entries := [] }, none)
  else if c.entries.contains k then
    ({ c with entries := k :: removeKey k c.entries }, none)
  else if c.entries.length < c.cap then
    ({ c with entries := k :: c.entries }, none)
  else
    let (init, evicted) := popLast c.entries
    ({ c with entries := k :: init }, evicted)

def lruInvalidateAll (c : StmtLruCache) : StmtLruCache :=
  { c with entries := [] }

/-! ### Part 2: Bounded Fork-Safe Sync Connection Pool -/

structure ConnMeta where
  connId : Nat
  createdAt : Nat
  lastUsedAt : Nat
  healthy : Bool
  inTx : Bool
  deriving DecidableEq, Repr

structure SyncPoolLimits where
  maxLifetime : Option Nat
  maxIdle : Option Nat
  deriving DecidableEq, Repr

structure PoolState where
  ownerPid : Nat
  maxSize : Nat
  inUse : Nat
  idle : List ConnMeta
  nextConnId : Nat
  deriving DecidableEq, Repr

def connLifetimeExpired (limits : SyncPoolLimits) (c : ConnMeta) (now : Nat) : Bool :=
  match limits.maxLifetime with
  | none => false
  | some lim => decide (now - c.createdAt ≥ lim)

def connIdleExpired (limits : SyncPoolLimits) (c : ConnMeta) (now : Nat) : Bool :=
  match limits.maxIdle with
  | none => false
  | some lim => decide (now - c.lastUsedAt ≥ lim)

def isConnReusable (limits : SyncPoolLimits) (c : ConnMeta) (now : Nat) : Bool :=
  c.healthy && !c.inTx && !connLifetimeExpired limits c now && !connIdleExpired limits c now

def isConnReturnable
    (limits : SyncPoolLimits) (c : ConnMeta) (now : Nat) (txResetOk : Bool) : Bool :=
  c.healthy && !connLifetimeExpired limits c now && (!c.inTx || txResetOk)

def poolAfterFork (st : PoolState) (childPid : Nat) : PoolState :=
  { st with
    ownerPid := childPid
    inUse := 0
    idle := [] }

def popReusableIdle (limits : SyncPoolLimits) (now : Nat) :
    List ConnMeta → Option ConnMeta × List ConnMeta
  | [] => (none, [])
  | c :: rest =>
    if isConnReusable limits c now then
      (some { c with lastUsedAt := now }, rest)
    else
      popReusableIdle limits now rest

inductive AcquireOutcome where
  | reused (conn : ConnMeta)
  | created (conn : ConnMeta)
  | exhausted
  deriving DecidableEq, Repr

def poolAcquire
    (st : PoolState)
    (limits : SyncPoolLimits)
    (currentPid : Nat)
    (now : Nat) : AcquireOutcome × PoolState :=
  let base := if st.ownerPid == currentPid then st else poolAfterFork st currentPid
  let (reusedOpt, remIdle) := popReusableIdle limits now base.idle
  match reusedOpt with
  | some conn =>
    if base.inUse + remIdle.length < base.maxSize then
      (.reused conn, { base with inUse := base.inUse + 1, idle := remIdle })
    else
      (.exhausted, { base with idle := remIdle })
  | none =>
    if base.inUse < base.maxSize then
      let fresh : ConnMeta :=
        { connId := base.nextConnId
          createdAt := now
          lastUsedAt := now
          healthy := true
          inTx := false }
      (.created fresh,
        { base with
          inUse := base.inUse + 1
          idle := remIdle
          nextConnId := base.nextConnId + 1 })
    else
      (.exhausted, { base with idle := remIdle })

inductive ReleaseOutcome where
  | returned (conn : ConnMeta)
  | discarded
  deriving DecidableEq, Repr

def poolRelease
    (st : PoolState)
    (limits : SyncPoolLimits)
    (conn : ConnMeta)
    (currentPid : Nat)
    (now : Nat)
    (txResetOk : Bool) : ReleaseOutcome × PoolState :=
  if st.ownerPid != currentPid then
    (.discarded, poolAfterFork st currentPid)
  else
    let nextInUse := st.inUse - 1
    if isConnReturnable limits conn now txResetOk && nextInUse + st.idle.length < st.maxSize then
      let cleaned : ConnMeta := { conn with lastUsedAt := now, inTx := false }
      (.returned cleaned, { st with inUse := nextInUse, idle := cleaned :: st.idle })
    else
      (.discarded, { st with inUse := nextInUse })

/-! ### Part 3: Fail-Open Read Safety & Circuit Breaker -/

inductive OpKind where
  | Read
  | Write
  deriving DecidableEq, Repr

inductive SemanticErrorKind where
  | doesNotExist
  | databaseError
  | integrityError
  | fieldError
  deriving DecidableEq, Repr

inductive ErrorClass where
  | InternalEngine
  | SemanticUserOrDb (kind : SemanticErrorKind)
  deriving DecidableEq, Repr

inductive NativeExecResult where
  | ok
  | err (cls : ErrorClass)
  deriving DecidableEq, Repr

structure BreakerState where
  closed : Bool
  openUntil : Nat
  consecutiveErrors : Nat
  threshold : Nat
  deriving DecidableEq, Repr

structure DispatchConfig where
  runtimeEnabled : Bool
  failOpen : Bool
  cooldownTicks : Nat
  deriving DecidableEq, Repr

inductive DispatchAction where
  | nativeSucceeded
  | delegatedStockDirectly
  | recoveredViaStockFallback
  | propagatedError (cls : ErrorClass)
  deriving DecidableEq, Repr

def isBreakerOpen (b : BreakerState) (now : Nat) : Bool :=
  !b.closed && decide (now < b.openUntil)

def recordBreakerSuccess (b : BreakerState) : BreakerState :=
  { b with closed := true, openUntil := 0, consecutiveErrors := 0 }

def recordBreakerInternalError (b : BreakerState) (now cooldownTicks : Nat) : BreakerState :=
  let nextCount := b.consecutiveErrors + 1
  if nextCount ≥ b.threshold then
    { b with
      closed := false
      openUntil := now + cooldownTicks
      consecutiveErrors := nextCount }
  else
    { b with
      consecutiveErrors := nextCount }

def dispatchOutcome
    (cfg : DispatchConfig)
    (b : BreakerState)
    (now : Nat)
    (op : OpKind)
    (nativeResult : NativeExecResult) : DispatchAction × BreakerState :=
  if !cfg.runtimeEnabled then
    (.delegatedStockDirectly, b)
  else if isBreakerOpen b now then
    (.delegatedStockDirectly, b)
  else
    match nativeResult with
    | .ok =>
      (.nativeSucceeded, recordBreakerSuccess b)
    | .err (.SemanticUserOrDb kind) =>
      (.propagatedError (.SemanticUserOrDb kind), b)
    | .err .InternalEngine =>
      let b' := recordBreakerInternalError b now cfg.cooldownTicks
      match op with
      | .Read =>
        if cfg.failOpen then
          (.recoveredViaStockFallback, b')
        else
          (.propagatedError .InternalEngine, b')
      | .Write =>
        (.propagatedError .InternalEngine, b')

end Stochelo.Wave22ProdReadiness
