import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

/-- Rich domain values: fixed-scale Decimal, Date (ordinal days),
DateTime (UTC epoch microseconds), Time (microseconds since midnight), and 128-bit UUID. -/
inductive RichVal where
  | decimal (scaled : Int)
  | date (days : Int)
  | datetime (micros : Int)
  | time (micros : Int)
  | uuid (hi lo : Nat)
  | null
  deriving DecidableEq, Repr

/-- Encoded database representation preserving injectivity and ordering per type tag. -/
inductive DbRichVal where
  | num (k : Int)
  | isoDate (days : Int)
  | isoDatetime (micros : Int)
  | isoTime (micros : Int)
  | uuidHex (hi lo : Nat)
  | null
  deriving DecidableEq, Repr

def encodeRichDb : RichVal → DbRichVal
  | .decimal k => .num k
  | .date d => .isoDate d
  | .datetime m => .isoDatetime m
  | .time m => .isoTime m
  | .uuid hi lo => .uuidHex hi lo
  | .null => .null

def decodeRichDb : DbRichVal → RichVal
  | .num k => .decimal k
  | .isoDate d => .date d
  | .isoDatetime m => .datetime m
  | .isoTime m => .time m
  | .uuidHex hi lo => .uuid hi lo
  | .null => .null

def richCmp : RichVal → RichVal → Option Ordering
  | .decimal a, .decimal b => some (compare a b)
  | .date a, .date b => some (compare a b)
  | .datetime a, .datetime b => some (compare a b)
  | .time a, .time b => some (compare a b)
  | .uuid h1 l1, .uuid h2 l2 =>
    match compare h1 h2 with
    | .eq => some (compare l1 l2)
    | ord => some ord
  | _, _ => none

def dbRichCmp : DbRichVal → DbRichVal → Option Ordering
  | .num a, .num b => some (compare a b)
  | .isoDate a, .isoDate b => some (compare a b)
  | .isoDatetime a, .isoDatetime b => some (compare a b)
  | .isoTime a, .isoTime b => some (compare a b)
  | .uuidHex h1 l1, .uuidHex h2 l2 =>
    match compare h1 h2 with
    | .eq => some (compare l1 l2)
    | ord => some ord
  | _, _ => none

/-- Deferred / immediate column loading mode matching Django `defer()` and `only()`. -/
inductive DeferMode where
  | deferSet (fields : List String)
  | onlySet (fields : List String)
  deriving DecidableEq, Repr

/-- Columns selected for a model query under `defer()` / `only()`, always retaining PK. -/
def projectColumns (allCols : List String) (pkCol : String) (mode : DeferMode) : List String :=
  match mode with
  | .deferSet ds => allCols.filter (fun c => c == pkCol || !ds.contains c)
  | .onlySet os => allCols.filter (fun c => c == pkCol || os.contains c)

/-- Hydrated model attribute state: either loaded in `__dict__` or `DEFERRED` (omitted). -/
inductive HydratedField where
  | loaded (v : Val)
  | deferred
  deriving DecidableEq, Repr

/-- Hydrates a row under `defer()` / `only()`, preserving non-deferred values and marking
omitted columns as `DEFERRED`. -/
def hydrateDeferredRow
    (allCols : List String) (pkCol : String) (mode : DeferMode) (row : Row)
    (col : String) : HydratedField :=
  if (projectColumns allCols pkCol mode).contains col then
    .loaded (row col)
  else
    .deferred

/-- `in_bulk(id_list, field_name)` evaluation returning an association list `(key, row)`. -/
def evalInBulk (rows : List Row) (keyCol : String) (idList : Option (List Val)) :
    List (Val × Row) :=
  match idList with
  | none => rows.map (fun r => (r keyCol, r))
  | some [] => []
  | some ids =>
    (rows.filter (fun r => ids.contains (r keyCol))).map (fun r => (r keyCol, r))

def lookupInBulk (m : List (Val × Row)) (k : Val) : Option Row :=
  match m with
  | [] => none
  | (key, row) :: rest => if key == k then some row else lookupInBulk rest k

/-- Row-locking specification for `select_for_update(...)`. -/
structure ForUpdateSpec where
  nowait : Bool
  skipLocked : Bool
  noKey : Bool
  ofTables : List String
  deriving DecidableEq, Repr

structure LockExecContext where
  inAtomicBlock : Bool
  vendorSupportsForUpdate : Bool
  deriving DecidableEq, Repr

inductive LockValidation where
  | ok
  | errInvalidOptions
  | errOutsideTransaction
  deriving DecidableEq, Repr

def validateForUpdate (ctx : LockExecContext) (spec : ForUpdateSpec) : LockValidation :=
  if spec.nowait && spec.skipLocked then
    .errInvalidOptions
  else if ctx.vendorSupportsForUpdate && !ctx.inAtomicBlock then
    .errOutsideTransaction
  else
    .ok

/-- Uncontended row lock acquisition preserves the exact projected result rows. -/
def evalSelectWithForUpdate
    (rows : List Row) (pred : Row → Bool) (_spec : ForUpdateSpec) : List Row :=
  rows.filter pred

/-- Named expression representing either `annotate(...)` (`selected = true`) or
`alias(...)` (`selected = false`). -/
structure NamedExprSpec where
  name : String
  selected : Bool
  deriving DecidableEq, Repr

def outputColumnNames (baseCols : List String) (exprs : List NamedExprSpec) : List String :=
  baseCols ++ (exprs.filter (fun e => e.selected)).map (fun e => e.name)

/-- PostgreSQL `DISTINCT ON (cols...)` keeping the first row for each unique key tuple. -/
def rowKeyTuple (cols : List String) (r : Row) : List Val :=
  cols.map r

def distinctOnAux (cols : List String) (seen : List (List Val)) : List Row → List Row
  | [] => []
  | r :: rest =>
    let k := rowKeyTuple cols r
    if seen.contains k then
      distinctOnAux cols seen rest
    else
      r :: distinctOnAux cols (k :: seen) rest

def evalDistinctOn (cols : List String) (rows : List Row) : List Row :=
  distinctOnAux cols [] rows

/-- Routing request for rich field types, deferred loading, row locking, and `DISTINCT ON`. -/
structure RichTypesRouteRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  supportedRichTypesOnly : Bool
  validDeferOrOnlyProjection : Bool
  validForUpdateContext : Bool
  validDistinctOnDialect : Bool
  validAliasAndNamedValues : Bool
  standardHydration : Bool
  deriving DecidableEq, Repr

inductive RichTypesRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeRichTypesQuery (req : RichTypesRouteRequest) : RichTypesRouteDecision :=
  if req.supportedVendor &&
     req.concreteNonProxyModel &&
     req.supportedRichTypesOnly &&
     req.validDeferOrOnlyProjection &&
     req.validForUpdateContext &&
     req.validDistinctOnDialect &&
     req.validAliasAndNamedValues &&
     req.standardHydration then
    .native
  else
    .fallbackDjango

end Stochelo
