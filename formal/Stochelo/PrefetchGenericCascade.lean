import Stochelo.Semantics

namespace Stochelo.PrefetchGenericCascade

/-! ### 1. `prefetch_related` Manager-Filter Preservation and Rich-PK Key Bijection -/

inductive PrefetchRelationKind where
  | forwardFk
  | reverseO2o
  | reverseFk
  | manyToMany
  deriving DecidableEq, Repr

inductive ManagerChoice where
  | baseManager
  | defaultManager
  deriving DecidableEq, Repr

/-- Django 6.0.11 `related_descriptors.py` manager selection for `prefetch_related`. -/
def djangoPrefetchManager : PrefetchRelationKind → ManagerChoice
  | .forwardFk => .baseManager
  | .reverseO2o => .baseManager
  | .reverseFk => .defaultManager
  | .manyToMany => .defaultManager

/-- Stochelo native `prefetch.py` manager selection when `custom_qs` is `None`. -/
def stocheloPrefetchManager : PrefetchRelationKind → ManagerChoice
  | .forwardFk => .baseManager
  | .reverseO2o => .baseManager
  | .reverseFk => .defaultManager
  | .manyToMany => .defaultManager

/-- Target row stored in the database carrying its encoded join key and payload. -/
structure DbPrefetchRow (DbKey Payload : Type) where
  dbKey : DbKey
  payload : Payload
  deriving DecidableEq, Repr

/-- Target row hydrated into Python carrying its decoded join key and payload. -/
structure PyPrefetchRow (PyKey Payload : Type) where
  pyKey : PyKey
  payload : Payload
  deriving DecidableEq, Repr

/-- Stochelo batched prefetch query execution: apply manager predicate and DB-prepped `IN` filter,
then decode join keys with `fromDb` before grouping onto each parent key `p`. -/
def nativePrefetchForParent
    {PyKey DbKey Payload : Type}
    [DecidableEq PyKey] [DecidableEq DbKey]
    (toDb : PyKey → DbKey)
    (fromDb : DbKey → PyKey)
    (mgrPred : DbPrefetchRow DbKey Payload → Bool)
    (rows : List (DbPrefetchRow DbKey Payload))
    (parentKeys : List PyKey)
    (p : PyKey) : List Payload :=
  let dbKeys := parentKeys.map toDb
  let fetched := rows.filter (fun r => mgrPred r && decide (r.dbKey ∈ dbKeys))
  let hydrated := fetched.map (fun r => PyPrefetchRow.mk (fromDb r.dbKey) r.payload)
  (hydrated.filter (fun hr => decide (hr.pyKey = p))).map (·.payload)

/-- Reference Django per-parent prefetch semantics in Python key space. -/
def djangoPrefetchForParent
    {PyKey DbKey Payload : Type}
    [DecidableEq PyKey]
    (fromDb : DbKey → PyKey)
    (mgrPred : DbPrefetchRow DbKey Payload → Bool)
    (rows : List (DbPrefetchRow DbKey Payload))
    (p : PyKey) : List Payload :=
  (rows.filter (fun r => mgrPred r && decide (fromDb r.dbKey = p))).map (·.payload)

/-! ### 2. `auto_now` + `db_default=Now()` Precedence and Custom-Field Write Admissibility -/

inductive AutoNowMode where
  | none
  | autoNowAdd
  | autoNow
  deriving DecidableEq, Repr

inductive WriteOpKind where
  | insertOp
  | updateOp
  deriving DecidableEq, Repr

inductive FieldDbDefaultKind where
  | none
  | constDefault
  | nowDefault
  | otherDefault
  deriving DecidableEq, Repr

structure FieldWriteSpec where
  isStandardClass : Bool
  isFileField : Bool
  isAutoField : Bool
  isDateOrDateTime : Bool
  isGenerated : Bool
  hasCustomPlaceholder : Bool
  hasStandardPreSave : Bool
  autoNowMode : AutoNowMode
  dbDefault : FieldDbDefaultKind
  deriving DecidableEq, Repr

def isAutoNowOrAdd (m : AutoNowMode) : Bool :=
  match m with
  | .none => false
  | .autoNowAdd => true
  | .autoNow => true

def isNowDbDefaultField (s : FieldWriteSpec) : Bool :=
  s.isStandardClass && !s.isAutoField && s.isDateOrDateTime && (s.dbDefault == .nowDefault)

/-- `spec.has_now_db_default` in `schema.py`: omits column for `RETURNING` only when `auto_now`/`auto_now_add` is absent. -/
def hasOmittedNowDbDefault (s : FieldWriteSpec) : Bool :=
  !isAutoNowOrAdd s.autoNowMode && isNowDbDefaultField s

def isDbReturningAllowed (s : FieldWriteSpec) : Bool :=
  (s.isStandardClass && !s.isAutoField && s.dbDefault == .constDefault) || isNowDbDefaultField s

def isCustomPreSaveOk (s : FieldWriteSpec) : Bool :=
  !s.isStandardClass &&
  !s.isFileField &&
  !s.isAutoField &&
  !s.isGenerated &&
  !s.hasCustomPlaceholder &&
  s.hasStandardPreSave

def fieldSupportsNativeInsert (s : FieldWriteSpec) : Bool :=
  if s.isGenerated || s.hasCustomPlaceholder then
    false
  else
    let defaultOk :=
      match s.dbDefault with
      | .none => true
      | .constDefault => s.isStandardClass && !s.isAutoField
      | .nowDefault => isNowDbDefaultField s
      | .otherDefault => false
    if !defaultOk then
      false
    else if s.isFileField then
      s.isStandardClass
    else if s.isAutoField then
      s.isStandardClass
    else if s.hasStandardPreSave then
      true
    else
      s.isDateOrDateTime && s.isStandardClass

inductive WriteInputVal where
  | scalar (v : Val)
  | dbDefaultMarker
  | expressionOrModel
  deriving DecidableEq, Repr

inductive WriteBindAction where
  | bindDirect (v : Val)
  | bindDeferredPrep (v : Val)
  | omitNowReturning
  | fallback
  deriving DecidableEq, Repr

/-- Resolution of a `DateField`/`DateTimeField` with `auto_now`/`auto_now_add` and `db_default=Now()`. -/
def resolveAutoNowAction
    (mode : AutoNowMode)
    (hasNowDefault : Bool)
    (op : WriteOpKind)
    (pyNow : Val)
    (inp : WriteInputVal) : WriteBindAction :=
  match op, mode with
  | .insertOp, .autoNow => .bindDeferredPrep pyNow
  | .insertOp, .autoNowAdd => .bindDeferredPrep pyNow
  | .insertOp, .none =>
    match inp with
    | .scalar v => .bindDeferredPrep v
    | .dbDefaultMarker => if hasNowDefault then .omitNowReturning else .fallback
    | .expressionOrModel => .fallback
  | .updateOp, .autoNow => .bindDeferredPrep pyNow
  | .updateOp, .autoNowAdd =>
    match inp with
    | .scalar v => .bindDeferredPrep v
    | .dbDefaultMarker => .fallback
    | .expressionOrModel => .fallback
  | .updateOp, .none =>
    match inp with
    | .scalar v => .bindDeferredPrep v
    | .dbDefaultMarker => .fallback
    | .expressionOrModel => .fallback

/-- Custom-field `_prep_write_scalar` action delegating to `DeferredDbPrep` (`get_db_prep_save`). -/
def planCustomFieldWrite (s : FieldWriteSpec) (inp : WriteInputVal) : WriteBindAction :=
  if !isCustomPreSaveOk s then
    .fallback
  else
    match inp with
    | .scalar v => .bindDeferredPrep v
    | .dbDefaultMarker => .fallback
    | .expressionOrModel => .fallback

/-- Evaluate a `DeferredDbPrep` write against a field's `get_db_prep_save` serializer. -/
def evalCustomFieldWrite
    (prepSave : Val → Val)
    (s : FieldWriteSpec)
    (inp : WriteInputVal) : Option Val :=
  match planCustomFieldWrite s inp with
  | .bindDeferredPrep v => some (prepSave v)
  | .bindDirect v => some v
  | .omitNowReturning => none
  | .fallback => none

/-- PostgreSQL `UNNEST` eligibility for bulk inserts when a model has custom fields. -/
def canUsePgUnnest (fields : List FieldWriteSpec) : Bool :=
  fields.all (fun s => !isCustomPreSaveOk s)

/-! ### 3. `GenericRelation` Cascade Completeness and Ordering -/

structure GenericRow where
  pk : Nat
  ctId : Nat
  objectId : String
  deriving DecidableEq, Repr

/-- Exact SQL predicate `WHERE content_type_id = targetCt AND object_id IN (prepped parent PKs)`. -/
def genericRowMatches
    (prepOid : Nat → String)
    (targetCt : Nat)
    (parentPks : List Nat)
    (row : GenericRow) : Bool :=
  (row.ctId == targetCt) && decide (row.objectId ∈ parentPks.map prepOid)

/-- Rows matched by executing `GenericRelation` cascade across arbitrary PK batches. -/
def genericMatchedAcrossBatches
    (prepOid : Nat → String)
    (targetCt : Nat)
    (batches : List (List Nat))
    (table : List GenericRow) : List GenericRow :=
  table.filter (fun r => batches.any (fun b => genericRowMatches prepOid targetCt b r))

/-- Reference Django `GenericRelation.bulk_related_objects` match over the full PK list. -/
def genericMatchedSingle
    (prepOid : Nat → String)
    (targetCt : Nat)
    (parentPks : List Nat)
    (table : List GenericRow) : List GenericRow :=
  table.filter (genericRowMatches prepOid targetCt parentPks)

inductive GenericDeletePhase where
  | fastDelete
  | collectedDelete
  deriving DecidableEq, Repr

structure GenericTargetFlags where
  isRootModel : Bool
  hasSignals : Bool
  hasOutgoingEdges : Bool
  isRestrictTarget : Bool
  inCascadeCycle : Bool
  deriving DecidableEq, Repr

/-- Fast-delete vs full-collection phase classification for a `GenericRelation` target model. -/
def classifyGenericTargetPhase (f : GenericTargetFlags) : GenericDeletePhase :=
  if f.isRootModel || f.hasSignals || f.hasOutgoingEdges || f.isRestrictTarget || f.inCascadeCycle then
    .collectedDelete
  else
    .fastDelete

/-- Whether a cascade edge introduces a non-null foreign key dependency edge for topological sorting. -/
inductive CascadeEdgeKind where
  | fkNonNull
  | fkNullable
  | genericRelation
  deriving DecidableEq, Repr

def addsNonNullDependency : CascadeEdgeKind → Bool
  | .fkNonNull => true
  | .fkNullable => false
  | .genericRelation => false

def addsFullCascadeEdge : CascadeEdgeKind → Bool
  | .fkNonNull => true
  | .fkNullable => true
  | .genericRelation => true

end Stochelo.PrefetchGenericCascade
