import Stochelo.Semantics

namespace Stochelo

/-- Target database dialect for direct wire execution. -/
inductive WireDialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

/-- Typed scalar value decoded directly from a native database wire buffer.
IEEE-754 floats are modeled by their exact 64-bit bit pattern (`UInt64`) for
decidable bitwise equality across direct wire and DB-API paths. -/
inductive WireVal where
  | null
  | int (n : Int)
  | floatBits (bits : UInt64)
  | str (s : String)
  | bool (b : Bool)
  deriving DecidableEq, Repr

/-- Column hydration specification for a primitive column. -/
structure WireColSpec where
  attname : String
  isBool : Bool
  deriving DecidableEq, Repr

/-- Coerce a single wire cell according to Django's boolean column coercion rule
(used on SQLite where `BooleanField` is stored as integer 0/1). -/
def coerceWireCell (isBool : Bool) (v : WireVal) : WireVal :=
  if !isBool then v
  else match v with
    | .null => .null
    | .bool b => .bool b
    | .int n => .bool (n != 0)
    | .floatBits bits => .bool (bits != 0 && bits != 0x8000000000000000)
    | .str s => .bool (!s.isEmpty)

/-- Materialized model/dict attribute list: `(attname, value)` pairs. -/
abbrev HydratedObj := List (String × WireVal)

/-- Intermediate DB-API row tuple allocated by Python DB-API drivers (`sqlite3`/`psycopg`). -/
structure DbapiRowTuple where
  cells : List WireVal
  deriving DecidableEq, Repr

def wireRowToDbapiTuple (buf : List WireVal) : DbapiRowTuple :=
  { cells := buf }

/-- DB-API hydration path: unpacks an intermediate Python tuple into attribute bindings. -/
def dbapiHydrateRow (specs : List WireColSpec) (buf : List WireVal) : HydratedObj :=
  let tup := wireRowToDbapiTuple buf
  (specs.zip tup.cells).map (fun (spec, cell) => (spec.attname, coerceWireCell spec.isBool cell))

def dbapiHydrateRows (specs : List WireColSpec) (rows : List (List WireVal)) : List HydratedObj :=
  rows.map (dbapiHydrateRow specs)

/-- Direct Rust wire hydration path: streams `(spec, cell)` straight from the native driver
row buffer into attribute bindings with zero intermediate row tuple allocation. -/
def directWireHydrateRow : List WireColSpec → List WireVal → HydratedObj
  | [], _ => []
  | _, [] => []
  | spec :: sRest, cell :: cRest =>
    (spec.attname, coerceWireCell spec.isBool cell) :: directWireHydrateRow sRest cRest

def directWireHydrateRows (specs : List WireColSpec) (rows : List (List WireVal)) : List HydratedObj :=
  rows.map (directWireHydrateRow specs)

/-- DB-API vs direct wire `values_list(flat=True)` hydration on column 0. -/
def dbapiHydrateFlat (isBool : Bool) (rows : List (List WireVal)) : List WireVal :=
  rows.map (fun buf =>
    match (wireRowToDbapiTuple buf).cells with
    | cell :: _ => coerceWireCell isBool cell
    | [] => .null)

def directWireHydrateFlat (isBool : Bool) (rows : List (List WireVal)) : List WireVal :=
  rows.map (fun buf =>
    match buf with
    | cell :: _ => coerceWireCell isBool cell
    | [] => .null)

/-- Database visibility state modeling Django's connection alongside a separate read-only
Rust wire connection. -/
structure DbVisibilityState where
  committed : List Row
  djangoTxBuf : Option (List Row)
  inAtomicBlock : Bool
  autocommit : Bool

/-- Well-formedness invariant: outside any atomic block with autocommit enabled,
Django's connection holds no uncommitted private transaction buffer. -/
def txStateWellFormed (st : DbVisibilityState) : Prop :=
  st.inAtomicBlock = false → st.autocommit = true → st.djangoTxBuf = none

/-- Snapshot observed by Django's active database connection. -/
def observeDjango (st : DbVisibilityState) : List Row :=
  match st.djangoTxBuf with
  | some uncommitted => uncommitted
  | none => st.committed

/-- Snapshot observed by a separate Rust wire connection (sees committed state only). -/
def observeDirectWire (st : DbVisibilityState) : List Row :=
  st.committed

/-- Apply a write executed on Django's connection. When `inAtomicBlock = false` and
`autocommit = true`, the write commits immediately; otherwise it stays buffered
in `djangoTxBuf` until commit. -/
def applyDjangoWrite (st : DbVisibilityState) (newRows : List Row) : DbVisibilityState :=
  if st.inAtomicBlock || !st.autocommit then
    { st with djangoTxBuf := some newRows }
  else
    { st with committed := newRows, djangoTxBuf := none }

/-- Commit an active Django transaction, flushing `djangoTxBuf` to `committed`. -/
def commitDjangoTx (st : DbVisibilityState) : DbVisibilityState :=
  let nextCommitted :=
    match st.djangoTxBuf with
    | some buf => buf
    | none => st.committed
  { committed := nextCommitted, djangoTxBuf := none, inAtomicBlock := false, autocommit := true }

/-- Structured segments of a Django `%s`-parameterized SQL string. -/
inductive SqlSegment where
  | raw (text : String)
  | stringLit (lit : String)
  | quotedIdent (ident : String)
  | placeholder
  deriving DecidableEq, Repr

/-- Rewritten SQL segments for SQLite (`?`) or PostgreSQL (`$1, $2, ...`). -/
inductive TargetSegment where
  | raw (text : String)
  | stringLit (lit : String)
  | quotedIdent (ident : String)
  | qmark (pos : Nat)
  | dollar (pos : Nat)
  deriving DecidableEq, Repr

/-- Count actual bind placeholders (ignoring `%s` inside string literals or quoted identifiers). -/
def countPlaceholders : List SqlSegment → Nat
  | [] => 0
  | .placeholder :: rest => 1 + countPlaceholders rest
  | _ :: rest => countPlaceholders rest

/-- Rewrite structured Django SQL segments into target dialect segments, assigning
1-based positional indices starting at `nextIdx`. -/
def rewriteSegments (d : WireDialect) : List SqlSegment → Nat → List TargetSegment
  | [], _ => []
  | .raw s :: rest, idx => .raw s :: rewriteSegments d rest idx
  | .stringLit s :: rest, idx => .stringLit s :: rewriteSegments d rest idx
  | .quotedIdent s :: rest, idx => .quotedIdent s :: rewriteSegments d rest idx
  | .placeholder :: rest, idx =>
    let tok := match d with
      | .sqlite => TargetSegment.qmark idx
      | .postgres => TargetSegment.dollar idx
    tok :: rewriteSegments d rest (idx + 1)

/-- Extract the ordered list of 1-based parameter indices emitted in rewritten segments. -/
def targetParamIndices : List TargetSegment → List Nat
  | [] => []
  | .qmark p :: rest => p :: targetParamIndices rest
  | .dollar p :: rest => p :: targetParamIndices rest
  | _ :: rest => targetParamIndices rest

/-- Render rewritten segments back to an executable SQL string. -/
def renderTargetSegment : TargetSegment → String
  | .raw s => s
  | .stringLit s => s
  | .quotedIdent s => s
  | .qmark _ => "?"
  | .dollar p => "$" ++ toString p

def renderTargetSql (segs : List TargetSegment) : String :=
  String.join (segs.map renderTargetSegment)

/-- Lex a Django SQL string into structured segments (handling `'...'` with `''` escapes,
`"..."` with `""` escapes, `%%` literal percent inside and outside quotes, and `%s`
placeholders). -/
private partial def scanQuoted (quote : Char) (acc : List Char) : List Char → (String × List Char)
  | [] => (String.ofList acc.reverse, [])
  | '%' :: '%' :: rest => scanQuoted quote ('%' :: acc) rest
  | c :: rest =>
    if c == quote then
      match rest with
      | c2 :: rest2 =>
        if c2 == quote then
          scanQuoted quote (c2 :: c :: acc) rest2
        else
          (String.ofList (c :: acc).reverse, rest)
      | [] => (String.ofList (c :: acc).reverse, [])
    else
      scanQuoted quote (c :: acc) rest

private partial def flushRaw (rawAcc : List Char) (segs : List SqlSegment) : List SqlSegment :=
  if rawAcc.isEmpty then segs
  else .raw (String.ofList rawAcc.reverse) :: segs

private partial def lexDjangoSqlLoop
    (rawAcc : List Char) (segs : List SqlSegment) : List Char → List SqlSegment
  | [] => (flushRaw rawAcc segs).reverse
  | '\'' :: rest =>
    let segs' := flushRaw rawAcc segs
    let (lit, rem) := scanQuoted '\'' ['\''] rest
    lexDjangoSqlLoop [] (.stringLit lit :: segs') rem
  | '"' :: rest =>
    let segs' := flushRaw rawAcc segs
    let (ident, rem) := scanQuoted '"' ['"'] rest
    lexDjangoSqlLoop [] (.quotedIdent ident :: segs') rem
  | '%' :: 's' :: rest =>
    let segs' := flushRaw rawAcc segs
    lexDjangoSqlLoop [] (.placeholder :: segs') rest
  | '%' :: '%' :: rest =>
    lexDjangoSqlLoop ('%' :: rawAcc) segs rest
  | c :: rest =>
    lexDjangoSqlLoop (c :: rawAcc) segs rest

def tokenizeDjangoSql (sql : String) : List SqlSegment :=
  lexDjangoSqlLoop [] [] sql.toList

def rewriteDjangoSqlString (d : WireDialect) (sql : String) : String × List Nat :=
  let segs := tokenizeDjangoSql sql
  let target := rewriteSegments d segs 1
  (renderTargetSql target, targetParamIndices target)

/-- Slice 11 direct wire execution routing request capturing every mandatory safety guard. -/
structure Slice11WireRouteRequest where
  directDriverEnabled : Bool
  supportedVendor : Bool
  notInAtomicBlock : Bool
  autocommitEnabled : Bool
  notDebugCursor : Bool
  notQueriesLogged : Bool
  notMemorySqlite : Bool
  primitiveColumnsOnly : Bool
  noCustomConverters : Bool
  supportedParamsOnly : Bool
  deriving DecidableEq, Repr

inductive Slice11WireDecision where
  | directWire
  | dbapiNative
  deriving DecidableEq, Repr

def routeSlice11DirectWire (req : Slice11WireRouteRequest) : Slice11WireDecision :=
  if req.directDriverEnabled &&
     req.supportedVendor &&
     req.notInAtomicBlock &&
     req.autocommitEnabled &&
     req.notDebugCursor &&
     req.notQueriesLogged &&
     req.notMemorySqlite &&
     req.primitiveColumnsOnly &&
     req.noCustomConverters &&
     req.supportedParamsOnly then
    .directWire
  else
    .dbapiNative

end Stochelo
