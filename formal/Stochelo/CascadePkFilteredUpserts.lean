import Stochelo.Semantics
import Stochelo.Writes
import Stochelo.Upserts

namespace Stochelo

/-!
# PR 16 Formal Semantics: Cascade PK Coercion/Normalization, Filtered Upserts & Bulk Update,
and Per-Model Own-Dict Cache Isolation

Executable specifications for:
- Strict primitive-type guards in `_normalize_instance_pk`, `_prep_pk_param`, and
  `_prep_pk_params` so non-matching Python values (such as a `uuid.UUID` on a `TextField` PK
  or a string/enum on an `IntegerField` PK) delegate to Django's `to_python` / `get_db_prep_value`
  and deduplicate cleanly with DB-returned keys during cascade collection.
- Filtered and custom-manager `get_or_create`, `update_or_create`, and `bulk_update`
  preserving base QuerySet predicates (`basePred`) during initial lookup, `IntegrityError`
  race retry, empty short-circuit, and `CASE`/`WHERE` bulk updates, while creating instances
  strictly from `defaults + kwargs`.
- Per-model own-`__dict__` cache lookup avoiding MRO bleed across model inheritance hierarchies.
-/

/-! ### 1. PK Normalization & DB-Parameter Preparation -/

inductive PkFieldKind where
  | fastInt
  | fastStr
  | uuidField
  | otherScalar
  deriving DecidableEq, Repr

inductive DbVendor where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive PyPkVal where
  | exactInt (n : Int)
  | intEnum (n : Int)
  | exactStr (s : String)
  | strEnum (s : String)
  | uuidObj (hex32 : String) (hyphenated : String)
  | intStr (raw : String) (parsed : Option Int)
  | otherVal (tag : String)
  deriving DecidableEq, Repr

inductive DbPkVal where
  | dbInt (n : Int)
  | dbStr (s : String)
  | dbUuid (hyphenated : String)
  | dbOther (tag : String)
  | dbError
  deriving DecidableEq, Repr

def PyPkVal.isExactInt : PyPkVal → Bool
  | .exactInt _ => true
  | _ => false

def PyPkVal.isExactStr : PyPkVal → Bool
  | .exactStr _ => true
  | _ => false

def PyPkVal.isExactUuid : PyPkVal → Bool
  | .uuidObj _ _ => true
  | _ => false

/-- Reference Django `Field.to_python` / `get_prep_value` normalization for supported PK scalar kinds. -/
def djangoNormalizePk (k : PkFieldKind) (v : PyPkVal) : Option PyPkVal :=
  match k with
  | .fastInt =>
    match v with
    | .exactInt n => some (.exactInt n)
    | .intEnum n => some (.exactInt n)
    | .intStr _ (some n) => some (.exactInt n)
    | _ => none
  | .fastStr =>
    match v with
    | .exactStr s => some (.exactStr s)
    | .strEnum s => some (.strEnum s)
    | .uuidObj _ hyph => some (.exactStr hyph)
    | .exactInt n => some (.exactStr (toString n))
    | .intEnum n => some (.exactStr (toString n))
    | .intStr raw _ => some (.exactStr raw)
    | .otherVal t => some (.exactStr t)
  | .uuidField =>
    match v with
    | .uuidObj hex hyph => some (.uuidObj hex hyph)
    | .exactStr s => some (.uuidObj s s)
    | _ => none
  | .otherScalar => some v

/-- Format a normalized Python PK value into its backend DB wire parameter. -/
def formatNormalizedForDb (vendor : DbVendor) (k : PkFieldKind) (v : PyPkVal) : DbPkVal :=
  match k, v with
  | .fastInt, .exactInt n => .dbInt n
  | .fastStr, .exactStr s => .dbStr s
  | .fastStr, .strEnum s => .dbStr s
  | .uuidField, .uuidObj hex hyph =>
    match vendor with
    | .sqlite => .dbStr hex
    | .postgres => .dbUuid hyph
  | .otherScalar, .otherVal t => .dbOther t
  | .otherScalar, .exactStr s => .dbOther s
  | .otherScalar, .exactInt n => .dbOther (toString n)
  | .otherScalar, .intEnum n => .dbOther (toString n)
  | .otherScalar, .strEnum s => .dbOther s
  | .otherScalar, .uuidObj _ hyph => .dbOther hyph
  | .otherScalar, .intStr raw _ => .dbOther raw
  | _, _ => .dbError

/-- Reference Django `Field.get_db_prep_value(v, connection=conn, prepared=False)`. -/
def djangoGetDbPrepPk (vendor : DbVendor) (k : PkFieldKind) (v : PyPkVal) : DbPkVal :=
  match djangoNormalizePk k v with
  | some norm => formatNormalizedForDb vendor k norm
  | none => .dbError

/-- Fixed Stochelo `_normalize_instance_pk`: bypasses `to_python` / `get_prep_value`
only when the runtime value matches the exact primitive Python type. -/
def nativeNormalizeInstancePk (k : PkFieldKind) (v : PyPkVal) : Option PyPkVal :=
  match k, v with
  | .fastInt, .exactInt n => some (.exactInt n)
  | .fastStr, .exactStr s => some (.exactStr s)
  | .uuidField, .uuidObj hex hyph => some (.uuidObj hex hyph)
  | _, _ => djangoNormalizePk k v

/-- Fixed Stochelo `_prep_pk_param`: bypasses `get_db_prep_value` only for exact `int` on
`is_fast_int` or exact `str` on `is_fast_str`. -/
def nativePrepPkParam (vendor : DbVendor) (k : PkFieldKind) (v : PyPkVal) : DbPkVal :=
  match k, v with
  | .fastInt, .exactInt n => .dbInt n
  | .fastStr, .exactStr s => .dbStr s
  | _, _ => djangoGetDbPrepPk vendor k v

/-- Fixed Stochelo `_prep_pk_params`: takes the zero-copy fast path only when every element
matches the exact primitive Python type for the PK field. -/
def nativePrepPkParams (vendor : DbVendor) (k : PkFieldKind) (vs : List PyPkVal) : List DbPkVal :=
  if k == .fastInt && vs.all PyPkVal.isExactInt then
    vs.map (fun v => match v with | .exactInt n => .dbInt n | _ => .dbError)
  else if k == .fastStr && vs.all PyPkVal.isExactStr then
    vs.map (fun v => match v with | .exactStr s => .dbStr s | _ => .dbError)
  else
    vs.map (djangoGetDbPrepPk vendor k)

/-- Pre-fix buggy `_prep_pk_param` model: blindly bypassed coercion for `fastInt`/`fastStr`,
binding a raw `UUID` object as 32-char hex on unified SQLite instead of hyphenated `str(uuid)`. -/
def legacyUncheckedPrepPkParam (vendor : DbVendor) (k : PkFieldKind) (v : PyPkVal) : DbPkVal :=
  match k, v with
  | .fastStr, .uuidObj hex _ =>
    match vendor with
    | .sqlite => .dbStr hex
    | .postgres => .dbUuid hex
  | _, _ => nativePrepPkParam vendor k v

/-- Deduplicate a list of keys preserving first appearance order. -/
def dedupKeys {α : Type} [DecidableEq α] : List α → List α
  | [] => []
  | x :: xs => x :: (dedupKeys xs).filter (fun y => y != x)

/-- Normalize and deduplicate collected instance/DB PKs for cascade collection. -/
def collectNormalizedPks (k : PkFieldKind) (pks : List PyPkVal) : List PyPkVal :=
  dedupKeys (pks.filterMap (nativeNormalizeInstancePk k))

/-- Match child rows `(childPk, childFk)` whose FK belongs to the prepared parent join values. -/
def matchCascadeChildren (preppedParents : List DbPkVal) (children : List (DbPkVal × DbPkVal)) :
    List DbPkVal :=
  (children.filter (fun row => preppedParents.contains row.2)).map Prod.fst

/-- Multi-hop `CASCADE -> CASCADE -> SET_NULL` execution model:
given prepared root PKs, find level-1 children, find level-2 grandchildren, and null out
level-3 `SET_NULL` FK slots referencing deleted grandchildren. -/
def applyTwoHopCascadeSetNull
    (preppedRoots : List DbPkVal)
    (midRows : List (DbPkVal × DbPkVal))
    (leafRows : List (DbPkVal × Option DbPkVal)) :
    List DbPkVal × List (DbPkVal × Option DbPkVal) :=
  let deletedMids := matchCascadeChildren preppedRoots midRows
  let updatedLeaves := leafRows.map (fun (pk, fkOpt) =>
    match fkOpt with
    | some fk => if deletedMids.contains fk then (pk, none) else (pk, some fk)
    | none => (pk, none))
  (deletedMids, updatedLeaves)

/-! ### 2. Filtered & Custom-Manager Upserts and Bulk Update -/

/-- Effective lookup predicate combining base QuerySet predicate `basePred`,
explicit lookup kwargs predicate `kwPred`, and static emptiness `isEmpty`. -/
def filteredLookupPred (basePred kwPred : Row → Bool) (isEmpty : Bool) (r : Row) : Bool :=
  !isEmpty && basePred r && kwPred r

inductive UpsertOutcome where
  | found (rows : List Row) (obj : Row)
  | created (rows : List Row) (obj : Row)
  | multipleObjects
  | integrityError

/-- Count matches capped at `MAX_GET_RESULTS` semantics: 0, 1, or >1. -/
def lookupMatches (pred : Row → Bool) (rows : List Row) : List Row :=
  rows.filter pred

/-- Reference Django `QuerySet.get_or_create` on a filtered QuerySet (`basePred`, `isEmpty`)
with optional concurrent race simulation (`concurrentRow : Option Row`).
`createRow` is constructed solely from `defaults + kwargs` (never from `basePred`). -/
def evalFilteredGetOrCreate
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) : UpsertOutcome :=
  let hits := if isEmpty then [] else lookupMatches (fun r => basePred r && kwPred r) rows
  match hits with
  | [single] => .found rows single
  | _ :: _ :: _ => .multipleObjects
  | [] =>
    match raceConflict with
    | none => .created (rows ++ [createRow]) createRow
    | some maybeConcurrent =>
      let rowsAfterRace :=
        match maybeConcurrent with
        | some r => rows ++ [r]
        | none => rows
      let retryHits :=
        if isEmpty then [] else lookupMatches (fun r => basePred r && kwPred r) rowsAfterRace
      match retryHits with
      | [single] => .found rowsAfterRace single
      | _ :: _ :: _ => .multipleObjects
      | [] => .integrityError

/-- Stochelo native `native_get_or_create` using `filteredLookupPred` and `isEmpty` short-circuit. -/
def nativeFilteredGetOrCreate
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) : UpsertOutcome :=
  let pred := filteredLookupPred basePred kwPred isEmpty
  let hits := if isEmpty then [] else rows.filter pred
  match hits with
  | [single] => .found rows single
  | _ :: _ :: _ => .multipleObjects
  | [] =>
    match raceConflict with
    | none => .created (rows ++ [createRow]) createRow
    | some maybeConcurrent =>
      let rowsAfterRace :=
        match maybeConcurrent with
        | some r => rows ++ [r]
        | none => rows
      if isEmpty then
        .integrityError
      else
        match rowsAfterRace.filter pred with
        | [single] => .found rowsAfterRace single
        | _ :: _ :: _ => .multipleObjects
        | [] => .integrityError

/-- Reference & native filtered `update_or_create`: looks up via `filteredLookupPred`,
creates with `createRow` on miss, or updates the single matched row with `updateDefaults`
by primary key while leaving all other rows (including rows hidden by `basePred`) untouched. -/
def evalFilteredUpdateOrCreate
    (pkCol : String)
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (updateDefaults : List (String × Val))
    (raceConflict : Option (Option Row))
    (rows : List Row) : UpsertOutcome :=
  match evalFilteredGetOrCreate basePred kwPred isEmpty createRow raceConflict rows with
  | .created nextRows obj => .created nextRows obj
  | .multipleObjects => .multipleObjects
  | .integrityError => .integrityError
  | .found nextRows hit =>
    let updatedHit := applyAssignments updateDefaults hit
    let updatedRows := nextRows.map (fun r =>
      if r pkCol == hit pkCol then applyAssignments updateDefaults r else r)
    .found updatedRows updatedHit

/-- Django reference filtered `QuerySet.bulk_update`:
`queryset.filter(pk__in=pks).update(CASE ...)` checks `basePred r && pk ∈ pks`. -/
def djangoFilteredBulkUpdate
    (pkCol : String)
    (basePred : Row → Bool)
    (isEmpty : Bool)
    (items : List BulkUpdateItem)
    (rows : List Row) : List Row × Nat :=
  if isEmpty || items.isEmpty then
    (rows, 0)
  else
    let updated := rows.map (fun r =>
      if basePred r then
        match items.find? (fun it => r pkCol == it.1) with
        | some (_, assigns) => applyAssignments assigns r
        | none => r
      else
        r)
    let affected := (rows.filter (fun r =>
      basePred r && (items.find? (fun it => r pkCol == it.1)).isSome)).length
    (updated, affected)

/-- Stochelo native filtered `bulk_update`:
`UPDATE tbl SET col = CASE pk WHEN ... END WHERE pk IN (...) AND (basePred)`. -/
def nativeFilteredBulkUpdate
    (pkCol : String)
    (basePred : Row → Bool)
    (isEmpty : Bool)
    (items : List BulkUpdateItem)
    (rows : List Row) : List Row × Nat :=
  if isEmpty || items.isEmpty then
    (rows, 0)
  else
    let updated := rows.map (fun r =>
      match items.find? (fun it => r pkCol == it.1) with
      | some (_, assigns) => if basePred r then applyAssignments assigns r else r
      | none => r)
    let affected := (rows.filter (fun r =>
      (items.find? (fun it => r pkCol == it.1)).isSome && basePred r)).length
    (updated, affected)

/-! ### 3. Per-Model Own-Dict Cache Isolation -/

inductive ModelClassEntry (α : Type) where
  | root (classId : Nat) (ownCache : Option α)
  | sub (classId : Nat) (ownCache : Option α) (parent : ModelClassEntry α)

/-- Own-`__dict__` cache lookup (`cls.__dict__.get(attr)`): reads only `cls`'s own entry,
never walking `parent` in the MRO. -/
def ownDictCacheGet {α : Type} : ModelClassEntry α → Option α
  | .root _ ownCache => ownCache
  | .sub _ ownCache _ => ownCache

/-- Naive `getattr(cls, attr)` lookup that walks the MRO and bleeds parent caches to subclasses. -/
def mroCacheGet {α : Type} : ModelClassEntry α → Option α
  | .root _ ownCache => ownCache
  | .sub _ (some v) _ => some v
  | .sub _ none p => mroCacheGet p

end Stochelo
