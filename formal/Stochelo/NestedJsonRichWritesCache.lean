import Stochelo.JsonKeysTransformsExprs
import Stochelo.WireRichTypes

namespace Stochelo

/-!
# PR 15 Formal Semantics: Nested JSON Key Lookups, Validated Rich-String Writes,
# and Process/Schema Wire Metadata Caching

Executable specifications for:
- Nested JSON path `has_keys` and `has_any_keys` (and `has_key`) under both SQLite
  full-path `JSON_TYPE(col, path ++ [k]) IS NOT NULL` compilation and PostgreSQL
  prefix traversal (`->` / `#>`) + `?&` / `?|` compilation, including missing
  intermediate segments, non-object intermediates, `NULL` columns / LEFT JOINs,
  and guarded 3VL negation.
- Validated rich-string write coercion (`DecimalField`, `DateField`, `TimeField`,
  `DateTimeField`) preserving raw Python model attributes, exact DB-prepared values,
  invalid-string fallback to Django validation, and `USE_TZ` naive/aware guards.
- `PyOnceLock` constructor cache purity and observational equivalence.
- Per-schema `(alias, vendor, ops, tz)` wire-metadata cache soundness, including
  timezone-invariance for models without timezone-sensitive fields.
- Live `FieldSpec.has_standard_exact_lookup` fast path equivalence with full
  `Field.get_lookup("exact")` across class-level and instance-level lookup changes.
-/

/-! ### 1. Nested JSON Path `has_keys` & `has_any_keys` -/

/-- Check whether `path` resolves to any JSON value (including JSON `null`) inside `doc`. -/
def jsonPathExists (path : List JsonStep) (doc : Option JsonVal) : Bool :=
  (doc.bind (evalJsonPath path)).isSome

/-- SQLite full-path compilation of nested `has_keys`: checks `JSON_TYPE(col, path ++ [k]) IS NOT NULL`
for every key `k` in `ks`. -/
def evalNestedJsonHasKeysSqlite
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : Bool :=
  ks.all (fun k => jsonPathExists (path ++ [.key k]) doc)

/-- SQLite full-path compilation of nested `has_any_keys`: checks `JSON_TYPE(col, path ++ [k]) IS NOT NULL`
for at least one key `k` in `ks`. -/
def evalNestedJsonHasAnyKeysSqlite
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : Bool :=
  ks.any (fun k => jsonPathExists (path ++ [.key k]) doc)

/-- PostgreSQL prefix traversal followed by `?&` (`has_keys`): missing intermediate path
or `NULL` column yields SQL `UNKNOWN` (`.u`). -/
def evalNestedJsonHasKeysPg
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  evalJsonHasKeys ks (doc.bind (evalJsonPath path))

/-- PostgreSQL prefix traversal followed by `?|` (`has_any_keys`): missing intermediate path
or `NULL` column yields SQL `UNKNOWN` (`.u`). -/
def evalNestedJsonHasAnyKeysPg
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  evalJsonHasAnyKeys ks (doc.bind (evalJsonPath path))

/-- Guarded 3VL negation for nested `has_keys` (`NOT (pred AND col IS NOT NULL)`). -/
def evalNestedJsonHasKeysNegPg
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not (TriBool.and (evalNestedJsonHasKeysPg path ks doc) (TriBool.ofBool doc.isSome))

/-- Guarded 3VL negation for nested `has_any_keys` (`NOT (pred AND col IS NOT NULL)`). -/
def evalNestedJsonHasAnyKeysNegPg
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not (TriBool.and (evalNestedJsonHasAnyKeysPg path ks doc) (TriBool.ofBool doc.isSome))

/-- Guarded 3VL negation on SQLite (`NOT (pred AND col IS NOT NULL)`). -/
def evalNestedJsonHasKeysNegSqlite
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not
    (TriBool.and (TriBool.ofBool (evalNestedJsonHasKeysSqlite path ks doc)) (TriBool.ofBool doc.isSome))

def evalNestedJsonHasAnyKeysNegSqlite
    (path : List JsonStep) (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not
    (TriBool.and (TriBool.ofBool (evalNestedJsonHasAnyKeysSqlite path ks doc)) (TriBool.ofBool doc.isSome))

/-! ### 2. Validated Rich-String Write Coercion -/

inductive RichWriteField where
  | decimal
  | date
  | time
  | datetime (useTz : Bool)
  deriving DecidableEq, Repr

inductive RichWriteInput where
  | strVal (raw : String)
  | floatVal (isFinite : Bool) (raw : String)
  deriving DecidableEq, Repr

inductive ParsedRichVal where
  | decimalVal (canonical : String) (isFinite : Bool)
  | dateVal (iso : String)
  | timeVal (iso : String) (hasTz : Bool)
  | datetimeVal (iso : String) (isAware : Bool)
  deriving DecidableEq, Repr

inductive WritePrepOutcome where
  | native (dbParam : ParsedRichVal) (pyAttr : RichWriteInput)
  | fallbackToDjango
  deriving DecidableEq, Repr

/-- Reference Django write outcome: valid finite inputs succeed with raw Python attribute
preserved and DB parameter prepared via `to_python`, while invalid/non-finite inputs
raise `ValidationError`, naive datetimes under `USE_TZ = true` emit `RuntimeWarning`,
and aware datetimes under `USE_TZ = false` raise `ValueError`. -/
def prepRichStringWrite
    (parseFn : RichWriteField → RichWriteInput → Option ParsedRichVal)
    (field : RichWriteField)
    (input : RichWriteInput) : WritePrepOutcome :=
  match field, input with
  | .decimal, .floatVal false _ => .fallbackToDjango
  | _, _ =>
    match parseFn field input with
    | none => .fallbackToDjango
    | some parsed =>
      match field, parsed with
      | .decimal, .decimalVal _ true => .native parsed input
      | .date, .dateVal _ => .native parsed input
      | .time, .timeVal _ false => .native parsed input
      | .datetime true, .datetimeVal _ true => .native parsed input
      | .datetime false, .datetimeVal _ false => .native parsed input
      | _, _ => .fallbackToDjango

/-! ### 3. `PyOnceLock` Constructor Cache Purity -/

structure OnceCell (α : Type) where
  slot : Option α
  deriving DecidableEq, Repr

def onceCellGetOrInit {α : Type} (cell : OnceCell α) (init : Unit → α) : α × OnceCell α :=
  match cell.slot with
  | some v => (v, cell)
  | none =>
    let v := init ()
    (v, { slot := some v })

def onceCellEvalSeq {α : Type} (init : Unit → α) : Nat → OnceCell α → List α
  | 0, _ => []
  | n + 1, cell =>
    let (v, nextCell) := onceCellGetOrInit cell init
    v :: onceCellEvalSeq init n nextCell

/-! ### 4. Per-Schema Wire Metadata Cache & TZ-Invariance -/

def fieldKindIsTzSensitive : WireFieldKind → Bool
  | .datetime => true
  | .customConverter => true
  | _ => false

def modelHasTzSensitiveField (fields : List WireFieldKind) : Bool :=
  fields.any fieldKindIsTzSensitive

def computeModelWireMeta
    (d : WireDialect) (tz : WireTzState) (fields : List WireFieldKind) :
    Option (List WireCoercionTag) :=
  fields.mapM (selectFieldWireCoercion d tz)

structure HybridWireCacheKey where
  alias : String
  dialect : WireDialect
  opsTag : Nat
  tzKey : Option WireModelCacheKey
  deriving DecidableEq, Repr

def makeHybridWireCacheKey
    (alias : String)
    (d : WireDialect)
    (opsTag : Nat)
    (tz : WireTzState)
    (hasTzField : Bool) : HybridWireCacheKey :=
  { alias := alias
    dialect := d
    opsTag := opsTag
    tzKey := if hasTzField then some (wireCacheKeyOf d tz) else none }

structure WireCacheEntry where
  key : HybridWireCacheKey
  val : Option (List WireCoercionTag)
  deriving DecidableEq, Repr

def lookupWireCache
    (cache : List WireCacheEntry) (k : HybridWireCacheKey) :
    Option (Option (List WireCoercionTag)) :=
  (cache.find? (fun e => e.key == k)).map (fun e => e.val)

def getOrComputeWireMeta
    (cache : List WireCacheEntry)
    (alias : String)
    (d : WireDialect)
    (opsTag : Nat)
    (tz : WireTzState)
    (fields : List WireFieldKind) :
    Option (List WireCoercionTag) × List WireCacheEntry :=
  let key := makeHybridWireCacheKey alias d opsTag tz (modelHasTzSensitiveField fields)
  match lookupWireCache cache key with
  | some cached => (cached, cache)
  | none =>
    let computed := computeModelWireMeta d tz fields
    (computed, { key := key, val := computed } :: cache)

def WireCacheSound (fields : List WireFieldKind) (cache : List WireCacheEntry) : Prop :=
  ∀ e ∈ cache,
    ∀ alias d opsTag tz,
      e.key = makeHybridWireCacheKey alias d opsTag tz (modelHasTzSensitiveField fields) →
      e.val = computeModelWireMeta d tz fields

/-! ### 5. Live `has_standard_exact_lookup` Fast Path -/

inductive LookupClassId where
  | stdExact
  | stdIntExact
  | stdRelatedExact
  | customLookup (name : String)
  | customTransform (name : String)
  deriving DecidableEq, Repr

def isStandardExactClass : LookupClassId → Bool
  | .stdExact | .stdIntExact | .stdRelatedExact => true
  | .customLookup _ | .customTransform _ => false

def isLookupSubclass : LookupClassId → Bool
  | .customTransform _ => false
  | _ => true

/-- Reference Django `Field.get_lookup("exact") in STANDARD_EXACT_LOOKUPS` semantics. -/
def fullHasStandardExactLookup
    (classExact : Option LookupClassId)
    (instanceExact : Option LookupClassId) : Bool :=
  let raw := match instanceExact with
    | some c => some c
    | none => classExact
  match raw with
  | some c => isLookupSubclass c && isStandardExactClass c
  | none => false

/-- Fast `FieldSpec.has_standard_exact_lookup` property without `partial` or `issubclass`. -/
def fastHasStandardExactLookup
    (classExact : Option LookupClassId)
    (instanceExact : Option LookupClassId) : Bool :=
  match instanceExact with
  | some c => isStandardExactClass c
  | none =>
    match classExact with
    | some c => isStandardExactClass c
    | none => false

end Stochelo
