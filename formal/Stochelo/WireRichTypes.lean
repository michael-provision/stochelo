import Stochelo.WireExec
import Stochelo.RichTypes

namespace Stochelo

/-- Extended wire coercion tags covering primitive and rich Django field types. -/
inductive WireCoercionTag where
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
  deriving DecidableEq, Repr

/-- Standard vs custom Django concrete field descriptors inspected by wire routing. -/
inductive WireFieldKind where
  | primitive (isBool : Bool)
  | uuid
  | date
  | datetime
  | time
  | decimal (maxDigits : Nat) (decimalPlaces : Nat)
  | json (hasCustomDecoder : Bool)
  | binary
  | customConverter
  deriving DecidableEq, Repr

/-- Runtime timezone guard state captured by the wire model cache key. -/
structure WireTzState where
  useTz : Bool
  connTzIsUtc : Bool
  activeTzName : String
  deriving DecidableEq, Repr

/-- Cache key separating wire metadata across dialect and timezone settings. -/
structure WireModelCacheKey where
  dialect : WireDialect
  useTz : Bool
  connTzIsUtc : Option Bool
  activeTzName : Option String
  deriving DecidableEq, Repr

def wireCacheKeyOf (d : WireDialect) (tz : WireTzState) : WireModelCacheKey :=
  if tz.useTz then
    { dialect := d
      useTz := true
      connTzIsUtc := some tz.connTzIsUtc
      activeTzName := some tz.activeTzName }
  else
    { dialect := d
      useTz := false
      connTzIsUtc := match d with | .postgres => some tz.connTzIsUtc | .sqlite => none
      activeTzName := none }

/-- UTC guard for direct wire `DateTimeField` decoding across SQLite and PostgreSQL.
Under `USE_TZ = false`, SQLite stores naive timestamps directly while PostgreSQL stores
`TIMESTAMPTZ` in UTC, so PostgreSQL requires `connTzIsUtc = true` even when `USE_TZ = false`. -/
def wireDateTimeCoercion (d : WireDialect) (tz : WireTzState) : Option WireCoercionTag :=
  if !tz.useTz then
    match d with
    | .sqlite => some .datetimeNaive
    | .postgres => if tz.connTzIsUtc then some .datetimeNaive else none
  else if tz.connTzIsUtc && tz.activeTzName == "UTC" then
    some .datetimeUtc
  else
    none

/-- Maximum SQLite decimal scale and digit precision supported directly on wire. -/
def maxWireSqliteDecimalPlaces : Nat := 30
def maxWireSqliteDecimalDigits : Nat := 38

/-- Select the wire coercion tag for a Django field, or `none` when DB-API fallback is required. -/
def selectFieldWireCoercion
    (d : WireDialect) (tz : WireTzState) (fk : WireFieldKind) : Option WireCoercionTag :=
  match fk with
  | .primitive isBool =>
    some (if d == .sqlite && isBool then .bool else .none)
  | .uuid => some .uuid
  | .date => some .date
  | .datetime => wireDateTimeCoercion d tz
  | .time => some .time
  | .decimal maxDigits dp =>
    match d with
    | .postgres => some .decimalUnquantized
    | .sqlite =>
      if dp <= maxWireSqliteDecimalPlaces && maxDigits > 0 && maxDigits <= maxWireSqliteDecimalDigits then
        some (.decimalQuantized dp)
      else
        none
  | .json hasCustomDecoder =>
    if hasCustomDecoder then none else some .json
  | .binary => some .bytes
  | .customConverter => none

/-- Typed rich values decoded from a wire row cell. -/
inductive RichWireVal where
  | null
  | int (n : Int)
  | floatBits (bits : UInt64)
  | str (s : String)
  | bool (b : Bool)
  | uuid (hi lo : Nat)
  | date (pgDays : Int)
  | datetimeNaive (pgMicros : Int)
  | datetimeUtc (pgMicros : Int)
  | time (micros : Int)
  | decimal (mantissa : Int) (scale : Nat)
  | json (payload : String)
  | bytes (raw : List UInt8)
  deriving DecidableEq, Repr

/-- Raw wire cells received from SQLite or PostgreSQL wire protocols. -/
inductive RawWireCell where
  | null
  | int (n : Int)
  | floatBits (bits : UInt64)
  | str (s : String)
  | bool (b : Bool)
  | uuidRaw (hi lo : Nat)
  | dateDays (pgDays : Int)
  | pgTimestampNaive (pgMicros : Int)
  | pgTimestampTz (pgMicros : Int)
  | sqliteIsoDateTime (pgMicros : Int) (offsetSecs : Option Int)
  | timeMicros (micros : Int)
  | numeric (mantissa : Int) (scale : Nat)
  | jsonPayload (payload : String)
  | blob (raw : List UInt8)
  deriving DecidableEq, Repr

/-- Direct Rust wire decoding of a raw cell under an explicit coercion tag. -/
def decodeRichWireCell (tag : WireCoercionTag) (cell : RawWireCell) : Option RichWireVal :=
  match cell with
  | .null =>
    match tag with
    | .count => some (.int 0)
    | _ => some .null
  | .int n =>
    match tag with
    | .none | .int | .count => some (.int n)
    | .bool => some (.bool (n != 0))
    | .decimalUnquantized => some (.decimal n 0)
    | .decimalQuantized dp => some (.decimal (n * (10 ^ dp : Nat)) dp)
    | _ => none
  | .floatBits bits =>
    match tag with
    | .none | .float => some (.floatBits bits)
    | .bool => some (.bool (bits != 0 && bits != 0x8000000000000000))
    | _ => none
  | .str s =>
    match tag with
    | .none | .str => some (.str s)
    | .bool => some (.bool (!s.isEmpty))
    | _ => none
  | .bool b =>
    match tag with
    | .none | .bool => some (.bool b)
    | .int | .count => some (.int (if b then 1 else 0))
    | _ => none
  | .uuidRaw hi lo =>
    match tag with
    | .uuid => some (.uuid hi lo)
    | _ => none
  | .dateDays d =>
    match tag with
    | .date => some (.date d)
    | _ => none
  | .pgTimestampNaive us =>
    match tag with
    | .datetimeNaive => some (.datetimeNaive us)
    | _ => none
  | .pgTimestampTz us =>
    match tag with
    | .datetimeUtc => some (.datetimeUtc us)
    | .datetimeNaive => some (.datetimeNaive us)
    | _ => none
  | .sqliteIsoDateTime us off =>
    match tag, off with
    | .datetimeNaive, none => some (.datetimeNaive us)
    | .datetimeUtc, none => some (.datetimeUtc us)
    | .datetimeUtc, some 0 => some (.datetimeUtc us)
    | _, _ => none
  | .timeMicros us =>
    match tag with
    | .time => some (.time us)
    | _ => none
  | .numeric m sc =>
    match tag with
    | .decimalUnquantized => some (.decimal m sc)
    | .decimalQuantized _ => some (.decimal m sc)
    | _ => none
  | .jsonPayload p =>
    match tag with
    | .json => some (.json p)
    | _ => none
  | .blob raw =>
    match tag with
    | .bytes => some (.bytes raw)
    | _ => none

/-- Projected column specification combining attname and wire coercion tag. -/
structure WireProjectedCol where
  attname : String
  tag : WireCoercionTag
  deriving DecidableEq, Repr

/-- Project wire columns under Django `defer()` / `only()`, always retaining PK. -/
def projectWireCols
    (allCols : List WireProjectedCol) (pkAtt : String) (mode : DeferMode) :
    List WireProjectedCol :=
  match mode with
  | .deferSet ds => allCols.filter (fun c => c.attname == pkAtt || !ds.contains c.attname)
  | .onlySet os => allCols.filter (fun c => c.attname == pkAtt || os.contains c.attname)

/-- Hydrate a projected wire row into `(attname, value)` pairs stored in `__dict__`. -/
def hydrateWireProjectedRow :
    List WireProjectedCol → List RawWireCell → Option (List (String × RichWireVal))
  | [], [] => some []
  | col :: cRest, cell :: rRest => do
    let v ← decodeRichWireCell col.tag cell
    let tail ← hydrateWireProjectedRow cRest rRest
    pure ((col.attname, v) :: tail)
  | _, _ => none

/-- Compute Django's `Model.get_deferred_fields()` over concrete attnames given loaded pairs. -/
def getDeferredAttnames (allAtts : List String) (loaded : List (String × RichWireVal)) :
    List String :=
  let loadedAtts := loaded.map Prod.fst
  allAtts.filter (fun a => !loadedAtts.contains a)

/-- Custom-init / `from_db` hydration on wire-decoded rows: maps each concrete attname to
`some val` if present in `loaded`, or `none` (`DEFERRED`) if omitted. -/
def lookupLoadedAttr (att : String) : List (String × RichWireVal) → Option RichWireVal
  | [] => none
  | (k, v) :: rest => if k == att then some v else lookupLoadedAttr att rest

def fromDbHydrateAttrs
    (allAtts : List String) (loaded : List (String × RichWireVal)) :
    List (String × Option RichWireVal) :=
  allAtts.map (fun a => (a, lookupLoadedAttr a loaded))

/-- Input parameter before `resolve_db_params` (either already concrete or `DeferredDbPrep`). -/
inductive RawQueryParam where
  | concrete (v : RichWireVal)
  | deferredDbPrep (prepared : RichWireVal)
  deriving DecidableEq, Repr

/-- Resolved parameter handed to Rust wire execution (always concrete, never `DeferredDbPrep`). -/
structure ResolvedWireParam where
  val : RichWireVal
  deriving DecidableEq, Repr

def resolveDbParam : RawQueryParam → ResolvedWireParam
  | .concrete v => { val := v }
  | .deferredDbPrep v => { val := v }

def resolveDbParams (params : List RawQueryParam) : List ResolvedWireParam :=
  params.map resolveDbParam

end Stochelo
