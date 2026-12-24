import Stochelo.WireRichTypes
import Stochelo.WireV2

namespace Stochelo

/-- Extended wire coercion tags including `duration`, decimal quantization, and rich types. -/
inductive DecimalIpWireTag where
  | none
  | bool
  | int
  | float
  | str
  | count
  | uuid
  | date
  | datetimeNaive
  | datetimeUtc
  | time
  | decimalUnquantized
  | decimalQuantized (dp : Nat)
  | json
  | bytes
  | duration
  deriving DecidableEq, Repr

/-- Standard Django fields covered by decimal, IP address, and duration wire routing. -/
inductive DecimalIpFieldKind where
  | decimal (maxDigits : Nat) (decimalPlaces : Nat)
  | genericIp
  | duration
  deriving DecidableEq, Repr

/-- Execution plan produced by `_field_hybrid_wire_coercion`: either pure Rust wire
coercion with zero Python converters, or hybrid wire execution that runs SQL and row
fetching over direct Rust wire and applies Django's exact field/ops converter. -/
inductive DecimalIpWirePlan where
  | direct (tag : DecimalIpWireTag)
  | hybridSqliteDecimal (maxDigits : Nat) (decimalPlaces : Nat)
  deriving DecidableEq, Repr

/-- Select the direct or hybrid wire plan for decimal, IP address, and duration field kinds.
Valid `DecimalField(max_digits > 0, decimal_places >= 0)`, `GenericIPAddressField`,
and `DurationField` never fall back out of direct wire on SQLite or PostgreSQL. -/
def selectDecimalIpWirePlan (d : WireDialect) (fk : DecimalIpFieldKind) : Option DecimalIpWirePlan :=
  match fk with
  | .decimal maxDigits dp =>
    match d with
    | .postgres =>
      if maxDigits > 0 then some (.direct .decimalUnquantized) else none
    | .sqlite =>
      if maxDigits == 0 then
        none
      else if dp <= maxWireSqliteDecimalPlaces && maxDigits <= maxWireSqliteDecimalDigits then
        some (.direct (.decimalQuantized dp))
      else
        some (.hybridSqliteDecimal maxDigits dp)
  | .genericIp => some (.direct .none)
  | .duration => some (.direct .duration)

/-- Raw value fetched from SQLite for a `DecimalField` column. -/
inductive SqliteDecimalCell where
  | null
  | int (n : Int)
  | floatBits (bits : UInt64)
  deriving DecidableEq, Repr

/-- Abstract representation of a Python `decimal.Decimal` produced under a specific
`decimal.Context(prec=maxDigits)` and scale `decimalPlaces`. -/
inductive QuantizedDecimal where
  | null
  | quantized (raw : SqliteDecimalCell) (prec : Nat) (dp : Nat)
  deriving DecidableEq, Repr

/-- Django's exact SQLite `DecimalField` converter semantics (`get_decimalfield_converter`):
preserves `NULL` and quantizes numeric cells under `Context(prec = maxDigits)` to scale `dp`. -/
def djangoSqliteDecimalConvert (maxDigits dp : Nat) (cell : SqliteDecimalCell) :
    QuantizedDecimal :=
  match cell with
  | .null => .null
  | _ => .quantized cell maxDigits dp

/-- Evaluate a SQLite decimal wire plan against a raw SQLite cell.
Both the fast direct Rust quantization path (`dp <= 30 ∧ maxDigits <= 38`, given exact
precision agreement) and the high-precision hybrid wire path preserve Django's converter. -/
def evalSqliteDecimalPlan
    (plan : DecimalIpWirePlan) (maxDigits : Nat) (cell : SqliteDecimalCell) :
    Option QuantizedDecimal :=
  match plan with
  | .direct (.decimalQuantized dp) =>
    match cell with
    | .null => some .null
    | _ => some (.quantized cell maxDigits dp)
  | .hybridSqliteDecimal md dp =>
    some (djangoSqliteDecimalConvert md dp cell)
  | _ => none

/-- SQLite `GenericIPAddressField` wire decoding under `.none` (identity on strings and NULL). -/
def decodeSqliteIpCell (cell : Option String) : Option String :=
  cell

/-- PostgreSQL binary `INET` / `CIDR` wire payload model. -/
inductive PgInetAddr where
  | ipv4 (b0 b1 b2 b3 : UInt8) (bits : Nat) (isCidr : Bool)
  | ipv6 (words : List UInt16) (bits : Nat) (isCidr : Bool)
  deriving DecidableEq, Repr

def pgInetMaxBits : PgInetAddr → Nat
  | .ipv4 _ _ _ _ _ _ => 32
  | .ipv6 _ _ _ => 128

def pgInetBits : PgInetAddr → Nat
  | .ipv4 _ _ _ _ bits _ => bits
  | .ipv6 _ bits _ => bits

def pgInetIsCidr : PgInetAddr → Bool
  | .ipv4 _ _ _ _ _ isCidr => isCidr
  | .ipv6 _ _ isCidr => isCidr

def pgInetWellFormed : PgInetAddr → Prop
  | .ipv4 _ _ _ _ bits _ => bits ≤ 32
  | .ipv6 words bits _ => words.length = 8 ∧ bits ≤ 128

/-- PostgreSQL `inet_net_ntop` netmask suffix decision: omit `/32` (IPv4) and `/128` (IPv6)
for non-CIDR host `inet` values; emit `/bits` for any CIDR or non-host prefix length. -/
def pgInetEmitsMaskSuffix (addr : PgInetAddr) : Bool :=
  pgInetIsCidr addr || decide (pgInetBits addr < pgInetMaxBits addr)

/-- Binary encoding of a valid IPv4 `INET`/`CIDR` payload into the 8-byte PostgreSQL wire frame. -/
def encodePgIpv4Bytes (b0 b1 b2 b3 : UInt8) (bits : Nat) (isCidr : Bool) : Option (List UInt8) :=
  if bits ≤ 32 then
    some [2, UInt8.ofNat bits, if isCidr then 1 else 0, 4, b0, b1, b2, b3]
  else
    none

/-- Binary decoding of an 8-byte PostgreSQL IPv4 `INET`/`CIDR` wire frame. -/
def decodePgIpv4Bytes : List UInt8 → Option PgInetAddr
  | [2, bitsByte, cidrByte, 4, b0, b1, b2, b3] =>
    let bits := bitsByte.toNat
    if bits ≤ 32 then
      some (.ipv4 b0 b1 b2 b3 bits (cidrByte != 0))
    else
      none
  | _ => none

/-- Microseconds per day (`86_400_000_000`), matching Python `datetime.timedelta` and SQLite/PG. -/
def microsPerDay : Int := 86400000000
def microsPerSec : Int := 1000000

/-- Normalized Python `datetime.timedelta(days, seconds, microseconds)`. -/
structure PyTimeDelta where
  days : Int
  seconds : Int
  microseconds : Int
  deriving DecidableEq, Repr

def pyTimeDeltaNormalized (td : PyTimeDelta) : Prop :=
  0 ≤ td.seconds ∧ td.seconds < 86400 ∧ 0 ≤ td.microseconds ∧ td.microseconds < 1000000

/-- Total signed microseconds represented by a `PyTimeDelta`. -/
def durationToMicros (td : PyTimeDelta) : Int :=
  td.days * microsPerDay + td.seconds * microsPerSec + td.microseconds

/-- Decode signed microseconds into a normalized `PyTimeDelta` using Euclidean division,
matching Rust's `div_euclid` / `rem_euclid` in `pg_interval_to_dsu`. -/
def decodeMicrosToDelta (totalUs : Int) : PyTimeDelta :=
  let d := totalUs / microsPerDay
  let remDay := totalUs % microsPerDay
  let s := remDay / microsPerSec
  let u := remDay % microsPerSec
  { days := d, seconds := s, microseconds := u }

/-- Decode a PostgreSQL `INTERVAL (days, time_us, months)` using psycopg's exact calendar
expansion for `months` and Euclidean splitting of `time_us`. -/
def monthDaysExpansion (months : Int) : Int :=
  if months ≥ 0 then
    (months / 12) * 365 + (months % 12) * 30
  else
    -((-months / 12) * 365 + (-months % 12) * 30)

def decodePgInterval (days : Int) (timeUs : Int) (months : Int) : PyTimeDelta :=
  let base := decodeMicrosToDelta timeUs
  { days := days + monthDaysExpansion months + base.days
    seconds := base.seconds
    microseconds := base.microseconds }

/-- PostgreSQL unified session transaction state for pipelined `BEGIN` + query verification. -/
structure PgWireTxState where
  autocommit : Bool
  inTx : Bool
  deriving DecidableEq, Repr

/-- Possible wire outcomes for a `BEGIN` + query pair. -/
inductive PgBeginQueryOutcome where
  | bothOk (rows : Nat)
  | beginOkQueryErr (errCode : Nat)
  | beginErr (errCode : Nat)
  deriving DecidableEq, Repr

/-- Sequential `ensure_tx_started()` followed by `client.query()`. -/
def stepPgSequential (st : PgWireTxState) (outcome : PgBeginQueryOutcome) :
    PgWireTxState × Except Nat Nat :=
  if !st.autocommit && !st.inTx then
    match outcome with
    | .bothOk rows => ({ st with inTx := true }, .ok rows)
    | .beginOkQueryErr code => ({ st with inTx := true }, .error code)
    | .beginErr code => (st, .error code)
  else
    match outcome with
    | .bothOk rows => (st, .ok rows)
    | .beginOkQueryErr code => (st, .error code)
    | .beginErr code => (st, .error code)

/-- Pipelined `pipeline_ordered(batch_execute(BEGIN), query(stmt))` on a prepared-statement
cache hit: queues `BEGIN` strictly before `query`, updates `inTx := true` whenever `BEGIN`
succeeds (even if `query` returns an error), and returns the exact same state and result. -/
def stepPgPipelined (st : PgWireTxState) (outcome : PgBeginQueryOutcome) :
    PgWireTxState × Except Nat Nat :=
  let needsBegin := !st.autocommit && !st.inTx
  if needsBegin then
    match outcome with
    | .bothOk rows => ({ st with inTx := true }, .ok rows)
    | .beginOkQueryErr code => ({ st with inTx := true }, .error code)
    | .beginErr code => (st, .error code)
  else
    match outcome with
    | .bothOk rows => (st, .ok rows)
    | .beginOkQueryErr code => (st, .error code)
    | .beginErr code => (st, .error code)

/-- SQLite DB-API SQL keyword classification for prepared-statement cache hygiene. -/
inductive SqliteStmtKind where
  | selectKw
  | withKw
  | insertKw
  | updateKw
  | deleteKw
  | replaceKw
  | beginKw
  | commitKw
  | rollbackKw
  | savepointKw
  | releaseKw
  | createKw
  | dropKw
  | alterKw
  | detachKw
  | vacuumKw
  deriving DecidableEq, Repr

def isCacheableSqliteStmt : SqliteStmtKind → Bool
  | .selectKw | .withKw | .insertKw | .updateKw | .deleteKw | .replaceKw
  | .beginKw | .commitKw | .rollbackKw => true
  | _ => false

def invalidatesSqliteCache : SqliteStmtKind → Bool
  | .dropKw | .alterKw | .detachKw | .vacuumKw => true
  | _ => false

/-- Prepared-statement cache transition for SQLite DB-API execution. -/
def stepSqliteStmtCache (cache : List String) (kind : SqliteStmtKind) (sql : String) :
    List String :=
  if invalidatesSqliteCache kind then
    []
  else if isCacheableSqliteStmt kind then
    if cache.contains sql then cache else sql :: cache
  else
    cache

/-- Fast SQLite control operations (`begin`, `savepoint`, `rollbackToSavepoint`,
`releaseSavepoint`, `commit`, `rollback`) bypassing cursor wrapper allocation. -/
inductive FastControlOp where
  | beginTx
  | savepoint (sid : String)
  | rollbackToSavepoint (sid : String)
  | releaseSavepoint (sid : String)
  | commit
  | rollback
  deriving DecidableEq, Repr

def fastControlToUnifiedTxOp : FastControlOp → UnifiedTxOp
  | .beginTx => .beginTx
  | .savepoint sid => .savepoint sid
  | .rollbackToSavepoint sid => .rollbackToSavepoint sid
  | .releaseSavepoint sid => .releaseSavepoint sid
  | .commit => .commit
  | .rollback => .rollback

def stepFastControl (st : UnifiedSessionState) (op : FastControlOp) : UnifiedSessionState :=
  stepUnifiedTxOp st (fastControlToUnifiedTxOp op)

/-- Class-local schema cache model verifying zero module-global roots pinning dynamic models. -/
structure SchemaCacheHeap where
  globalRoots : List Nat
  classLocalAttr : Nat → Option Nat

def storeClassLocalSchema (h : SchemaCacheHeap) (modelId schemaId : Nat) : SchemaCacheHeap :=
  { globalRoots := h.globalRoots
    classLocalAttr := fun id => if id == modelId then some schemaId else h.classLocalAttr id }

end Stochelo
