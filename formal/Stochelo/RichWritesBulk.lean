import Stochelo.Semantics

namespace Stochelo

/-- Python-side JSON input values passed to a Django `JSONField` write or lookup.
Supports both Python lists and tuples (both encode to JSON arrays), nested objects,
finite vs non-finite floats, custom-encoder-handled values, and ORM expressions. -/
inductive PyJsonVal where
  | null
  | bool (b : Bool)
  | int (n : Int)
  | finiteFloat (bits : Int)
  | nonFiniteFloat
  | str (s : String)
  | list (items : List PyJsonVal)
  | tuple (items : List PyJsonVal)
  | dict (entries : List (String × PyJsonVal))
  | customObj (tag : String)
  | exprNode
  deriving Repr

/-- Canonical serialized JSON AST produced by `json.dumps` / database JSON adaptation. -/
inductive JsonNode where
  | jNull
  | jBool (b : Bool)
  | jInt (n : Int)
  | jFloat (bits : Int)
  | jStr (s : String)
  | jArray (items : List JsonNode)
  | jObject (entries : List (String × JsonNode))
  deriving Repr

mutual
/-- Standard JSON admissibility predicate matching `_is_valid_json_value`:
accepts `list` and `tuple`, finite floats, scalars, and nested `dict`,
while rejecting non-finite floats, custom objects, and ORM expressions. -/
def isValidStandardJson : PyJsonVal → Bool
  | .null => true
  | .bool _ => true
  | .int _ => true
  | .finiteFloat _ => true
  | .nonFiniteFloat => false
  | .str _ => true
  | .list xs => isValidStandardJsonList xs
  | .tuple xs => isValidStandardJsonList xs
  | .dict kvs => isValidStandardJsonDict kvs
  | .customObj _ => false
  | .exprNode => false

def isValidStandardJsonList : List PyJsonVal → Bool
  | [] => true
  | x :: xs => isValidStandardJson x && isValidStandardJsonList xs

def isValidStandardJsonDict : List (String × PyJsonVal) → Bool
  | [] => true
  | (_, v) :: kvs => isValidStandardJson v && isValidStandardJsonDict kvs
end

/-- Guard for native `JSONField` write and exact-lookup delegation to `DeferredDbPrep`.
ORM expressions always fall back; custom encoders delegate any non-expression value. -/
def isAdmissibleJsonWrite (hasCustomEncoder : Bool) (v : PyJsonVal) : Bool :=
  match v with
  | .exprNode => false
  | _ => hasCustomEncoder || isValidStandardJson v

mutual
/-- Exact JSON serialization semantics matching Python `json.dumps(..., cls=encoder)`:
both `.list` and `.tuple` encode identically as `.jArray`. -/
def serializeJson (customEnc : String → Option JsonNode) : PyJsonVal → Option JsonNode
  | .null => some .jNull
  | .bool b => some (.jBool b)
  | .int n => some (.jInt n)
  | .finiteFloat bits => some (.jFloat bits)
  | .nonFiniteFloat => none
  | .str s => some (.jStr s)
  | .list xs => (serializeJsonList customEnc xs).map .jArray
  | .tuple xs => (serializeJsonList customEnc xs).map .jArray
  | .dict kvs => (serializeJsonDict customEnc kvs).map .jObject
  | .customObj tag => customEnc tag
  | .exprNode => none

def serializeJsonList
    (customEnc : String → Option JsonNode) : List PyJsonVal → Option (List JsonNode)
  | [] => some []
  | x :: xs =>
    match serializeJson customEnc x, serializeJsonList customEnc xs with
    | some jx, some jxs => some (jx :: jxs)
    | _, _ => none

def serializeJsonDict
    (customEnc : String → Option JsonNode) :
    List (String × PyJsonVal) → Option (List (String × JsonNode))
  | [] => some []
  | (k, v) :: kvs =>
    match serializeJson customEnc v, serializeJsonDict customEnc kvs with
    | some jv, some jkvs => some ((k, jv) :: jkvs)
    | _, _ => none
end

/-- SQL parameter produced for `None` on a `JSONField`: writes produce SQL `NULL`,
while exact lookups (`filter(field=None)` / `get_or_create(field=None)`) match JSON `'null'`. -/
inductive JsonSqlBinding where
  | sqlNull
  | jsonValue (node : JsonNode)
  deriving Repr

def bindJsonWrite (customEnc : String → Option JsonNode) : PyJsonVal → Option JsonSqlBinding
  | .null => some .sqlNull
  | v => (serializeJson customEnc v).map .jsonValue

def bindJsonExactLookup (customEnc : String → Option JsonNode) (v : PyJsonVal) :
    Option JsonSqlBinding :=
  (serializeJson customEnc v).map .jsonValue

/-- Cached related model state stored in `obj._state.fields_cache` for a ForeignKey. -/
structure RelObjState where
  pk : Option Int
  db : String
  deriving DecidableEq, Repr

/-- Per-object ForeignKey state before bulk insert or bulk update preparation:
`attVal` is `obj.__dict__[fk.attname]`, and `cached` is `none` if absent from
`fields_cache`, `some none` if explicitly cached as `None`, or `some (some rel)` if a
related model instance is cached. -/
structure BulkFkField where
  attVal : Option Int
  cached : Option (Option RelObjState)
  deriving DecidableEq, Repr

/-- Result of synchronizing a single ForeignKey field before `bulk_create` / `bulk_update`,
matching Django's `Model._prepare_related_fields_for_save` plus database router check. -/
inductive BulkFkResult where
  | ok (syncedAtt : Option Int) (cacheCleared : Bool)
  | errUnsaved
  | errCrossDb
  deriving DecidableEq, Repr

def syncBulkFkField
    (targetDb : String)
    (allowRelation : String → String → Bool)
    (f : BulkFkField) : BulkFkResult :=
  match f.cached with
  | none => .ok f.attVal false
  | some none => .ok f.attVal false
  | some (some rel) =>
    match rel.pk with
    | none => .errUnsaved
    | some rpk =>
      if rel.db != targetDb && !allowRelation rel.db targetDb then
        .errCrossDb
      else
        match f.attVal with
        | none => .ok (some rpk) false
        | some cur =>
          if cur == rpk then
            .ok (some cur) false
          else
            .ok (some cur) true

/-- Post-synchronization invariant for a ForeignKey field: if a related instance remains
cached (not cleared), it has a saved PK and `syncedAtt` equals that saved PK. -/
def bulkFkPostInvariant (f : BulkFkField) (syncedAtt : Option Int) (cacheCleared : Bool) : Prop :=
  match f.cached with
  | some (some rel) =>
    cacheCleared = false → ∃ rpk, rel.pk = some rpk ∧ syncedAtt = some rpk
  | _ => syncedAtt = f.attVal

/-- Batch synchronization across all objects in a `bulk_create` or `bulk_update` call. -/
def syncBulkBatch
    (targetDb : String)
    (allowRelation : String → String → Bool) :
    List BulkFkField → Option (List (Option Int × Bool))
  | [] => some []
  | f :: fs =>
    match syncBulkFkField targetDb allowRelation f, syncBulkBatch targetDb allowRelation fs with
    | .ok att cleared, some rest => some ((att, cleared) :: rest)
    | _, _ => none

/-- Python binary input values accepted by Django's `BinaryField` (`bytes`, `bytearray`,
`memoryview`, or `None`). -/
inductive PyBinaryInput where
  | bytesVal (data : List UInt8)
  | bytearrayVal (data : List UInt8)
  | memoryviewVal (data : List UInt8)
  | null
  deriving DecidableEq, Repr

/-- Database BLOB / bytea representation after `BinaryField.get_db_prep_save` /
`get_db_prep_value`. -/
inductive DbBlobVal where
  | blob (data : List UInt8)
  | null
  deriving DecidableEq, Repr

def binaryBytes : PyBinaryInput → Option (List UInt8)
  | .bytesVal bs => some bs
  | .bytearrayVal bs => some bs
  | .memoryviewVal bs => some bs
  | .null => none

def encodeBinaryDb : PyBinaryInput → DbBlobVal
  | .bytesVal bs => .blob bs
  | .bytearrayVal bs => .blob bs
  | .memoryviewVal bs => .blob bs
  | .null => .null

def decodeBinaryDb : DbBlobVal → Option (List UInt8)
  | .blob bs => some bs
  | .null => none

def binaryExactMatch (stored : DbBlobVal) (query : PyBinaryInput) : TriBool :=
  match stored, encodeBinaryDb query with
  | .null, _ => .u
  | _, .null => .u
  | .blob a, .blob b => TriBool.ofBool (a == b)

/-- Base-10 integer string coercion for `IntegerField` / `AutoField` lookups and writes,
bounded by `[lo, hi]` (returning `none` to fall back to Django on invalid or out-of-range
inputs). -/
def coerceIntStringInBounds (lo hi : Int) (parsed : Option Int) : Option Int :=
  match parsed with
  | none => none
  | some n => if lo ≤ n && n ≤ hi then some n else none

end Stochelo
