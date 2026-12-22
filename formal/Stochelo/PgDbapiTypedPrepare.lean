namespace Stochelo

/-- PostgreSQL built-in type OID constants matching `pg_type.oid` and `psycopg._oids`. -/
def oidUnspecified : Nat := 0
def oidBool : Nat := 16
def oidBytea : Nat := 17
def oidChar : Nat := 18
def oidName : Nat := 19
def oidInt8 : Nat := 20
def oidInt2 : Nat := 21
def oidInt4 : Nat := 23
def oidText : Nat := 25
def oidOid : Nat := 26
def oidJson : Nat := 114
def oidFloat4 : Nat := 700
def oidFloat8 : Nat := 701
def oidBoolArray : Nat := 1000
def oidByteaArray : Nat := 1001
def oidInt2Array : Nat := 1005
def oidInt4Array : Nat := 1007
def oidInt8Array : Nat := 1016
def oidFloat8Array : Nat := 1022
def oidBpchar : Nat := 1042
def oidVarchar : Nat := 1043
def oidDate : Nat := 1082
def oidTime : Nat := 1083
def oidTimestamp : Nat := 1114
def oidTimestampArray : Nat := 1115
def oidDateArray : Nat := 1182
def oidTimeArray : Nat := 1183
def oidTimestamptz : Nat := 1184
def oidTimestamptzArray : Nat := 1185
def oidInterval : Nat := 1186
def oidIntervalArray : Nat := 1187
def oidNumericArray : Nat := 1231
def oidTimetz : Nat := 1266
def oidTimetzArray : Nat := 1270
def oidBit : Nat := 1560
def oidVarbit : Nat := 1562
def oidNumeric : Nat := 1700
def oidUuid : Nat := 2950
def oidUuidArray : Nat := 2951
def oidJsonb : Nat := 3802

/-- Exact `psycopg 3` integer width-to-OID classification. -/
def inferPgIntOid (n : Int) : Nat :=
  if -32768 ≤ n ∧ n ≤ 32767 then
    oidInt2
  else if -2147483648 ≤ n ∧ n ≤ 2147483647 then
    oidInt4
  else if -9223372036854775808 ≤ n ∧ n ≤ 9223372036854775807 then
    oidInt8
  else
    oidNumeric

/-- Predicate asserting an OID belongs to the numeric/integer parameter family. -/
def isNumericPgOid (oid : Nat) : Bool :=
  oid == oidInt2 || oid == oidInt4 || oid == oidInt8 || oid == oidNumeric

/-- Scalar Python DB-API parameter kinds modeled for `prepare_typed` OID inference. -/
inductive PyScalarParam where
  | none
  | bool
  | int (n : Int)
  | float
  | decimal
  | str
  | bytes
  | uuid
  | date
  | time (aware : Bool)
  | datetime (aware : Bool)
  | timedelta
  | json
  | jsonb
  | other
  deriving DecidableEq, Repr

/-- Top-level Python DB-API parameter kinds, including homogeneous or mixed sequences. -/
inductive PyDbapiParam where
  | scalar (s : PyScalarParam)
  | seq (elems : List PyDbapiParam)
  deriving Repr

/-- Map a scalar PostgreSQL OID to its PostgreSQL array type OID (`0` when unmapped). -/
def scalarOidToArrayOid (oid : Nat) : Nat :=
  if oid == oidBool then oidBoolArray
  else if oid == oidBytea then oidByteaArray
  else if oid == oidInt2 then oidInt2Array
  else if oid == oidInt4 then oidInt4Array
  else if oid == oidInt8 then oidInt8Array
  else if oid == oidFloat8 then oidFloat8Array
  else if oid == oidDate then oidDateArray
  else if oid == oidTime then oidTimeArray
  else if oid == oidTimestamp then oidTimestampArray
  else if oid == oidTimestamptz then oidTimestamptzArray
  else if oid == oidInterval then oidIntervalArray
  else if oid == oidTimetz then oidTimetzArray
  else if oid == oidNumeric then oidNumericArray
  else if oid == oidUuid then oidUuidArray
  else oidUnspecified

/-- Widening rank within the integer OID chain `INT2 < INT4 < INT8 < NUMERIC`. -/
def pgIntOidRank (oid : Nat) : Option Nat :=
  if oid == oidInt2 then some 0
  else if oid == oidInt4 then some 1
  else if oid == oidInt8 then some 2
  else if oid == oidNumeric then some 3
  else none

def pgIntOidOfRank : Nat → Nat
  | 0 => oidInt2
  | 1 => oidInt4
  | 2 => oidInt8
  | _ => oidNumeric

/-- Widen two integer OIDs to the narrowest integer/numeric OID covering both. -/
def widenPgIntOid (a b : Nat) : Option Nat :=
  match pgIntOidRank a, pgIntOidRank b with
  | some ra, some rb => some (pgIntOidOfRank (max ra rb))
  | _, _ => none

/-- Widen two top-level parameter OIDs (scalars or integer arrays) for `executemany`. -/
def widenPgParamOid (a b : Nat) : Nat :=
  if a == b then a
  else if a == 0 || b == 0 then 0
  else match widenPgIntOid a b with
    | some w => w
    | none =>
      let arrRank (oid : Nat) : Option Nat :=
        if oid == oidInt2Array then some 0
        else if oid == oidInt4Array then some 1
        else if oid == oidInt8Array then some 2
        else if oid == oidNumericArray then some 3
        else none
      match arrRank a, arrRank b with
      | some ra, some rb =>
        match max ra rb with
        | 0 => oidInt2Array
        | 1 => oidInt4Array
        | 2 => oidInt8Array
        | _ => oidNumericArray
      | _, _ => 0

/-- Infer scalar OID and whether the source Python value was a Python `int`. -/
def inferPgScalarOid : PyScalarParam → Nat × Bool
  | .none => (oidUnspecified, false)
  | .bool => (oidBool, false)
  | .int n => (inferPgIntOid n, true)
  | .float => (oidFloat8, false)
  | .decimal => (oidNumeric, false)
  | .str => (oidUnspecified, false)
  | .bytes => (oidBytea, false)
  | .uuid => (oidUuid, false)
  | .date => (oidDate, false)
  | .time false => (oidTime, false)
  | .time true => (oidTimetz, false)
  | .datetime false => (oidTimestamp, false)
  | .datetime true => (oidTimestamptz, false)
  | .timedelta => (oidInterval, false)
  | .json => (oidJson, false)
  | .jsonb => (oidJsonb, false)
  | .other => (oidUnspecified, false)

/-- Fold over sequence elements to find a homogeneous non-empty array element OID.
`None` elements are skipped; nested lists, strings, or incompatible types yield `none` (`OID 0`). -/
def inferPgSeqElemOid : List PyDbapiParam → Option (Nat × Bool) → Option (Option (Nat × Bool))
  | [], acc => some acc
  | .scalar .none :: rest, acc => inferPgSeqElemOid rest acc
  | .seq _ :: _, _ => none
  | .scalar s :: rest, acc =>
    let (elOid, elIsInt) := inferPgScalarOid s
    if elOid == 0 then
      none
    else
      match acc with
      | none => inferPgSeqElemOid rest (some (elOid, elIsInt))
      | some (curOid, curIsInt) =>
        if curOid == elOid && curIsInt == elIsInt then
          inferPgSeqElemOid rest (some (curOid, curIsInt))
        else if curIsInt && elIsInt then
          match widenPgIntOid curOid elOid with
          | some w => inferPgSeqElemOid rest (some (w, true))
          | none => none
        else
          none

/-- Exact `psycopg 3`-compatible parameter OID inference for `prepare_typed`. -/
def inferPgParamOid : PyDbapiParam → Nat
  | .scalar s => (inferPgScalarOid s).1
  | .seq elems =>
    match inferPgSeqElemOid elems none with
    | some (some (elemOid, _)) => scalarOidToArrayOid elemOid
    | _ => oidUnspecified

/-- Per-slot `executemany` OID accumulator distinguishing SQL `None` (`none`)
from a non-null unspecified value such as `str` (`some 0`). -/
def mergeExecManySlot (acc : Option Nat) (p : PyDbapiParam) : Option Nat :=
  match p with
  | .scalar .none => acc
  | _ =>
    let oid := inferPgParamOid p
    match acc with
    | none => some oid
    | some cur => some (widenPgParamOid cur oid)

def finalizeExecManySlot (acc : Option Nat) : Nat :=
  acc.getD oidUnspecified

/-- PostgreSQL overload resolution for 3-argument `SUBSTRING(text, $1, $2)`:
two numeric/integer parameter OIDs select the positional `(text, int, int)` overload,
whereas untyped (`0`) or `TEXT` (`25`) parameters select the POSIX regex/escape overload. -/
inductive SubstringOverload where
  | substrPosLen
  | substrRegexEscape
  deriving DecidableEq, Repr

def resolvePgSubstringOverload (oid1 oid2 : Nat) : SubstringOverload :=
  if isNumericPgOid oid1 && isNumericPgOid oid2 then
    .substrPosLen
  else
    .substrRegexEscape

/-- PostgreSQL type assignment for an untyped `VALUES ($1)` CTE column:
unspecified OID `0` defaults to `TEXT` (`25`), whereas an explicit OID is preserved. -/
def resolvePgValuesColumnOid (hintOid : Nat) : Nat :=
  if hintOid == oidUnspecified then oidText else hintOid

/-- Prepared statement cache key combining SQL text, raw-vs-rewritten mode, and inferred OIDs. -/
structure PgStmtCacheKey where
  sql : String
  isRaw : Bool
  paramOids : List Nat
  deriving DecidableEq, Repr

/-- Association-list model of `PgStmtCache`. -/
def PgStmtCache (α : Type) := List (PgStmtCacheKey × α)

def pgStmtCacheLookup {α : Type} (cache : PgStmtCache α) (key : PgStmtCacheKey) : Option α :=
  match cache with
  | [] => none
  | (k, v) :: rest => if k == key then some v else pgStmtCacheLookup rest key

def pgStmtCacheInsert {α : Type} (cache : PgStmtCache α) (key : PgStmtCacheKey) (val : α) :
    PgStmtCache α :=
  (key, val) :: cache

/-- Fixed-size `pg_type.typlen` table for PostgreSQL built-in types. -/
def pgTypeInternalSize (oid : Nat) : Option Int :=
  if oid == oidBool || oid == oidChar then some 1
  else if oid == oidInt2 then some 2
  else if oid == oidInt4 || oid == oidOid || oid == oidFloat4 || oid == oidDate then some 4
  else if oid == oidInt8 || oid == oidFloat8 || oid == oidTime ||
      oid == oidTimestamp || oid == oidTimestamptz then some 8
  else if oid == oidTimetz then some 12
  else if oid == oidInterval || oid == oidUuid then some 16
  else if oid == oidName then some 64
  else none

/-- Decoded PEP 249 / `psycopg.Column` metadata derived from `(oid, typemod)`. -/
structure PgColMetadata where
  displaySize : Option Int
  internalSize : Option Int
  precision : Option Int
  scale : Option Int
  deriving DecidableEq, Repr

/-- PostgreSQL `NUMERIC(precision, scale)` `atttypmod` encoding (`-1000 <= scale <= 1000`). -/
def encodePgNumericTypemod (precision : Nat) (scale : Int) : Int :=
  let scaleBits : Int := if scale < 0 then scale + 2048 else scale
  (precision : Int) * 65536 + scaleBits + 4

/-- Exact `psycopg._typemod` decoding from `(oid, typemod)` to `PgColMetadata`. -/
def decodePgColTypemod (oid : Nat) (typemod : Int) : PgColMetadata :=
  let internalSize := pgTypeInternalSize oid
  if oid == oidVarchar || oid == oidBpchar || oid == oidChar then
    let displaySize := if typemod ≥ 4 then some (typemod - 4) else none
    { displaySize, internalSize, precision := none, scale := none }
  else if oid == oidBit || oid == oidVarbit then
    let displaySize := if typemod ≥ 0 then some typemod else none
    { displaySize, internalSize, precision := none, scale := none }
  else if oid == oidNumeric then
    if typemod ≥ 4 then
      let adjusted := typemod - 4
      let precision := (adjusted / 65536) % 65536
      let rawScale := adjusted % 65536
      let scale := if rawScale ≥ 1024 then rawScale - 2048 else rawScale
      { displaySize := none, internalSize, precision := some precision, scale := some scale }
    else
      { displaySize := none, internalSize, precision := none, scale := none }
  else if oid == oidTime || oid == oidTimetz || oid == oidTimestamp || oid == oidTimestamptz then
    let precision := if typemod ≥ 0 then some (typemod % 65536) else none
    { displaySize := none, internalSize, precision, scale := none }
  else if oid == oidInterval then
    let precision :=
      if typemod ≥ 0 then
        let p := typemod % 65536
        if p ≠ 65535 then some p else none
      else
        none
    { displaySize := none, internalSize, precision, scale := none }
  else
    { displaySize := none, internalSize, precision := none, scale := none }

end Stochelo
