namespace Stochelo.Wave15PgProd

/-!
# Wave 15 PostgreSQL Production Hardening Specifications (`Wave15PgProdHardening.lean`)

Executable formal models for Wave 15 Branch 1:
1. PostgreSQL TLS / SSL mode decision lattice (`disable`, `allow`, `prefer`,
   `require`, `verify-ca`, `verify-full`) and Unix domain socket bypass.
2. Prepared statement threshold policy (`prepare_threshold = None | 0 | k`)
   for PgBouncer transaction pooling and `DISCARD ALL` / reconnect cache reset.
3. Connection health and usability state machine for `CONN_HEALTH_CHECKS`.
-/

/-! ### Part 1: TLS Mode Decision Lattice -/

inductive SslMode where
  | disable
  | allow
  | prefer
  | require
  | verifyCa
  | verifyFull
  deriving DecidableEq, Repr

inductive ServerSslPolicy where
  | plainOnly
  | sslOptional
  | sslRequired
  deriving DecidableEq, Repr

inductive CertOutcome where
  | validHostMatch
  | validHostMismatch
  | untrustedCa
  deriving DecidableEq, Repr

inductive ConnectResult where
  | connectedPlaintext
  | connectedTls
  | rejected
  deriving DecidableEq, Repr

def allowsPlaintextFallback : SslMode → Bool
  | .disable | .allow | .prefer => true
  | .require | .verifyCa | .verifyFull => false

def requiresTls : SslMode → Bool
  | .disable | .allow | .prefer => false
  | .require | .verifyCa | .verifyFull => true

def attemptsTls : SslMode → Bool
  | .disable => false
  | .allow | .prefer | .require | .verifyCa | .verifyFull => true

def verifiesCa (hasRootCert : Bool) : SslMode → Bool
  | .verifyCa | .verifyFull => true
  | .require => hasRootCert
  | .disable | .allow | .prefer => false

def verifiesHostname : SslMode → Bool
  | .verifyFull => true
  | .disable | .allow | .prefer | .require | .verifyCa => false

def certAccepted (mode : SslMode) (hasRootCert : Bool) (cert : CertOutcome) : Bool :=
  if verifiesHostname mode then
    cert == .validHostMatch
  else if verifiesCa hasRootCert mode then
    cert == .validHostMatch || cert == .validHostMismatch
  else
    true

def evalTcpConnect
    (mode : SslMode)
    (hasRootCert : Bool)
    (srv : ServerSslPolicy)
    (cert : CertOutcome) : ConnectResult :=
  match mode with
  | .disable =>
    match srv with
    | .sslRequired => .rejected
    | .plainOnly | .sslOptional => .connectedPlaintext
  | .allow =>
    match srv with
    | .plainOnly | .sslOptional => .connectedPlaintext
    | .sslRequired =>
      if certAccepted .require hasRootCert cert then .connectedTls else .rejected
  | .prefer =>
    match srv with
    | .plainOnly => .connectedPlaintext
    | .sslOptional | .sslRequired => .connectedTls
  | .require | .verifyCa | .verifyFull =>
    match srv with
    | .plainOnly => .rejected
    | .sslOptional | .sslRequired =>
      if certAccepted mode hasRootCert cert then .connectedTls else .rejected

def evalUnixConnect (_mode : SslMode) : ConnectResult :=
  .connectedPlaintext

/-! ### Part 2: Prepared Statement Threshold Policy -/

inductive PrepareThreshold where
  | disabled
  | after (k : Nat)
  deriving DecidableEq, Repr

def shouldPrepare : PrepareThreshold → Nat → Bool
  | .disabled, _ => false
  | .after k, hits => decide (hits ≥ k)

structure StmtCacheState where
  hits : Nat
  namedCount : Nat
  deriving DecidableEq, Repr

def emptyCache : StmtCacheState :=
  { hits := 0, namedCount := 0 }

def stepExec (th : PrepareThreshold) (st : StmtCacheState) : StmtCacheState :=
  if st.namedCount > 0 then
    st
  else if shouldPrepare th st.hits then
    { hits := st.hits, namedCount := 1 }
  else
    { hits := st.hits + 1, namedCount := 0 }

def execN (th : PrepareThreshold) : Nat → StmtCacheState → StmtCacheState
  | 0, st => st
  | n + 1, st => execN th n (stepExec th st)

def resetCache (_st : StmtCacheState) : StmtCacheState :=
  emptyCache

/-! ### Part 3: Connection Health and Usability State Machine -/

structure SessionHealth where
  clientOpen : Bool
  taskAlive : Bool
  ioErrored : Bool
  txAborted : Bool
  pingOk : Bool
  deriving DecidableEq, Repr

def isUsable (s : SessionHealth) : Bool :=
  s.clientOpen && s.taskAlive && !s.ioErrored && !s.txAborted && s.pingOk

inductive HealthCheckAction where
  | reuse
  | closeAndReconnect
  deriving DecidableEq, Repr

def onHealthCheck (enabled : Bool) (alreadyChecked : Bool) (s : SessionHealth) : HealthCheckAction :=
  if !enabled || alreadyChecked then
    .reuse
  else if isUsable s then
    .reuse
  else
    .closeAndReconnect

def terminateBackend (s : SessionHealth) : SessionHealth :=
  { s with clientOpen := false, taskAlive := false, ioErrored := true, pingOk := false }

def reconnectFresh : SessionHealth :=
  { clientOpen := true, taskAlive := true, ioErrored := false, txAborted := false, pingOk := true }

end Stochelo.Wave15PgProd
