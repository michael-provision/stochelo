import Stochelo.Semantics

namespace Stochelo.Wave14Temporal

/-!
# Wave 14 Temporal, Duration, Subquery KT, Sliced, and UUID Lookup Specifications

Executable formal specifications inside `namespace Stochelo.Wave14Temporal`:
1. Temporal and `DurationField` arithmetic algebra and NULL propagation
   (`DateTime + Duration`, `DateTime - Duration`, `Duration + DateTime`,
   `DateTime - DateTime`, `Duration + Duration`, `Duration - Duration`,
   `Duration * scalar`, `scalar * Duration`, `Duration / scalar`).
2. Explicit timezone `Trunc`/`Extract` offset delta sign inversion and source-kind guard.
3. Correlated `Subquery` inner `KT(...)` JSON text projection and `Substr` composition,
   plus deferred (`only()`/`defer()`) `GROUP BY` expression preservation.
4. `Sliced` 0-based Python `[a:b]` to 1-based SQL `SUBSTR(s, a + 1, b - a)` equivalence
   and guard rejection of negative indices, step, and inverted bounds.
5. `UUIDField` SQLite hyphen-normalization lookup invariance across all non-regex
   pattern lookups.
-/

/-! ### 1. Temporal and Duration Arithmetic Algebra and NULL Propagation -/

def addDtDur (dt d : Option Int) : Option Int :=
  match dt, d with
  | some t, some delta => some (t + delta)
  | _, _ => none

def addDurDt (d dt : Option Int) : Option Int :=
  match d, dt with
  | some delta, some t => some (delta + t)
  | _, _ => none

def subDtDur (dt d : Option Int) : Option Int :=
  match dt, d with
  | some t, some delta => some (t - delta)
  | _, _ => none

def subDtDt (a b : Option Int) : Option Int :=
  match a, b with
  | some x, some y => some (x - y)
  | _, _ => none

def addDurDur (a b : Option Int) : Option Int :=
  match a, b with
  | some x, some y => some (x + y)
  | _, _ => none

def subDurDur (a b : Option Int) : Option Int :=
  match a, b with
  | some x, some y => some (x - y)
  | _, _ => none

def mulDurScalar (d k : Option Int) : Option Int :=
  match d, k with
  | some delta, some s => some (delta * s)
  | _, _ => none

def mulScalarDur (k d : Option Int) : Option Int :=
  match k, d with
  | some s, some delta => some (s * delta)
  | _, _ => none

def divDurScalar (d k : Option Int) : Option Int :=
  match d, k with
  | some delta, some s => if s == 0 then none else some (delta / s)
  | _, _ => none

/-! ### 2. Explicit Timezone Truncation and Extraction Specifications -/

inductive DateSourceKind where
  | date
  | datetime
  | time
  deriving DecidableEq, Repr

inductive OffsetSign where
  | plus
  | minus
  deriving DecidableEq, Repr

def flipOffsetSign : OffsetSign → OffsetSign
  | .plus => .minus
  | .minus => .plus

structure TzDeltaName where
  base : String
  offset : Option (OffsetSign × String)
  deriving DecidableEq, Repr

def preparePgTzDelta (tz : TzDeltaName) : TzDeltaName :=
  match tz.offset with
  | none => tz
  | some (sign, off) => { base := tz.base, offset := some (flipOffsetSign sign, off) }

def tzinfoAllowedForSource (src : DateSourceKind) (hasExplicitTz : Bool) : Bool :=
  !hasExplicitTz || src == .datetime

def truncDayMinutes (localMinutes : Int) : Int :=
  (localMinutes / 1440) * 1440

def truncWithTzOffset (utcMinutes : Int) (offsetMinutes : Int) : Int :=
  truncDayMinutes (utcMinutes + offsetMinutes)

/-! ### 3. Subquery Inner KT Projection and Substr Composition -/

inductive JsonNode where
  | jNull
  | jStr (s : String)
  | jInt (n : Int)
  | jBool (b : Bool)
  | jObj (fields : List (String × JsonNode))
  deriving Repr

def lookupField (fields : List (String × JsonNode)) (k : String) : Option JsonNode :=
  match fields with
  | [] => none
  | (fk, fv) :: rest => if fk == k then some fv else lookupField rest k

def extractJsonPath : JsonNode → List String → Option JsonNode
  | node, [] => some node
  | .jObj fields, k :: rest =>
    match lookupField fields k with
    | some child => extractJsonPath child rest
    | none => none
  | _, _ :: _ => none

def jsonNodeToText : JsonNode → Option String
  | .jNull => none
  | .jStr s => some s
  | .jInt n => some (toString n)
  | .jBool true => some "true"
  | .jBool false => some "false"
  | .jObj _ => some "{}"

def evalKT (doc : JsonNode) (path : List String) : Option String :=
  match extractJsonPath doc path with
  | some node => jsonNodeToText node
  | none => none

structure TargetRow where
  parentId : Nat
  position : Nat
  snapshot : JsonNode
  deriving Repr

def evalSubqueryKTFirst
    (rows : List TargetRow)
    (outerPk : Nat)
    (path : List String) : Option String :=
  match rows.filter (fun r => r.parentId == outerPk) with
  | [] => none
  | first :: _ => evalKT first.snapshot path

def evalSubstrChars (optChars : Option (List Char)) (pos1 : Nat) (len : Option Nat) :
    Option (List Char) :=
  match optChars with
  | none => none
  | some cs =>
    let dropped := cs.drop (pos1 - 1)
    match len with
    | none => some dropped
    | some n => some (dropped.take n)

inductive GroupByItem where
  | col (colName : String)
  | expr (aliasName : String)
  deriving DecidableEq, Repr

def adjustDeferredGroupBy
    (selectedBaseCols : List String)
    (priorGroupBy : List GroupByItem) : List GroupByItem :=
  let baseItems := selectedBaseCols.map GroupByItem.col
  let exprItems := priorGroupBy.filter (fun item =>
    match item with
    | .expr _ => true
    | .col _ => false)
  baseItems ++ exprItems

/-! ### 4. Sliced 0-Based Python to 1-Based SQL SUBSTR Equivalence -/

def pySlice (cs : List Char) (start : Nat) (stop : Option Nat) : List Char :=
  match stop with
  | none => cs.drop start
  | some b => (cs.drop start).take (b - start)

def sqlSubstr (cs : List Char) (pos1 : Nat) (len : Option Nat) : List Char :=
  match len with
  | none => cs.drop (pos1 - 1)
  | some n => (cs.drop (pos1 - 1)).take n

def validateSliceSpec
    (start stop step : Option Int) : Option (Nat × Option Nat) :=
  if step.isSome then
    none
  else
    let startVal : Int := start.getD 0
    if startVal < 0 then
      none
    else
      match stop with
      | none => some (startVal.toNat + 1, none)
      | some stopVal =>
        if stopVal < 0 || stopVal < startVal then
          none
        else
          some (startVal.toNat + 1, some (stopVal - startVal).toNat)

/-! ### 5. UUID Hyphen-Normalization Lookup Invariance -/

inductive UuidTextOp where
  | iexact
  | contains
  | icontains
  | startswith
  | istartswith
  | endswith
  | iendswith
  deriving DecidableEq, Repr

def stripHyphens (cs : List Char) : List Char :=
  cs.filter (fun c => c != '-')

def asciiLower (cs : List Char) : List Char :=
  cs.map Char.toLower

def listContains [BEq α] (haystack needle : List α) : Bool :=
  match needle with
  | [] => true
  | _ =>
    let rec go : List α → Bool
      | [] => false
      | h :: t => if needle.isPrefixOf (h :: t) then true else go t
    go haystack

def listEndsWith [BEq α] (haystack needle : List α) : Bool :=
  needle.reverse.isPrefixOf haystack.reverse

def evalSqliteUuidTextLookup
    (storedHex : List Char)
    (op : UuidTextOp)
    (pat : List Char) : Bool :=
  let cleanPat := stripHyphens pat
  match op with
  | .iexact => asciiLower storedHex == asciiLower cleanPat
  | .contains => listContains storedHex cleanPat
  | .icontains => listContains (asciiLower storedHex) (asciiLower cleanPat)
  | .startswith => cleanPat.isPrefixOf storedHex
  | .istartswith => (asciiLower cleanPat).isPrefixOf (asciiLower storedHex)
  | .endswith => listEndsWith storedHex cleanPat
  | .iendswith => listEndsWith (asciiLower storedHex) (asciiLower cleanPat)

end Stochelo.Wave14Temporal
