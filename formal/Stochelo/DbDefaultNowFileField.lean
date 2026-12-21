import Stochelo.Semantics
import Stochelo.WireRichTypes

namespace Stochelo

/-! ### 1. `db_default=None` and `db_default=Now()` Insert + RETURNING Semantics -/

inductive ExtendedDbDefault where
  | none
  | constLit (v : Val)
  | constNull (nullable : Bool)
  | nowExpr (isDateOrDateTime : Bool)
  | otherExpr
  deriving DecidableEq, Repr

inductive InsertInputVal where
  | explicit (v : Val)
  | dbDefault
  deriving DecidableEq, Repr

structure InsertColSpec where
  colName : String
  isAutoPk : Bool
  defaultKind : ExtendedDbDefault
  deriving DecidableEq, Repr

def colSupportsNativeInsert (spec : InsertColSpec) : Bool :=
  match spec.defaultKind with
  | .none => true
  | .constLit _ => !spec.isAutoPk
  | .constNull nullable => !spec.isAutoPk && nullable
  | .nowExpr isDt => !spec.isAutoPk && isDt
  | .otherExpr => false

/-- Action planned for a single column on INSERT. -/
inductive InsertColAction where
  | bind (col : String) (v : Val)
  | omitAndReturn (col : String)
  | fallback
  deriving DecidableEq, Repr

def planSingleInsertCol (spec : InsertColSpec) (inp : InsertInputVal) : InsertColAction :=
  match inp with
  | .explicit v => .bind spec.colName v
  | .dbDefault =>
    if spec.isAutoPk then
      .omitAndReturn spec.colName
    else
      match spec.defaultKind with
      | .none => .bind spec.colName .null
      | .constLit c => .bind spec.colName c
      | .constNull true => .bind spec.colName .null
      | .constNull false => .fallback
      | .nowExpr true => .omitAndReturn spec.colName
      | .nowExpr false => .fallback
      | .otherExpr => .fallback

def plannedBoundCols (plan : List InsertColAction) : List (String × Val) :=
  plan.filterMap fun
    | .bind c v => some (c, v)
    | _ => none

def plannedReturningCols (plan : List InsertColAction) : List String :=
  plan.filterMap fun
    | .omitAndReturn c => some c
    | _ => none

def usesDefaultValuesSql (plan : List InsertColAction) : Bool :=
  (plannedBoundCols plan).isEmpty

/-- Hydrate a single column from its planned action, database-generated value, and converter. -/
def hydratePlannedCol
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (act : InsertColAction) : Option (String × Val) :=
  match act with
  | .bind c v => some (c, v)
  | .omitAndReturn c => some (c, dbConv c (dbGen c))
  | .fallback => none

/-- Reference Django INSERT + RETURNING hydration semantics for a single column. -/
def djangoInsertColResult
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (spec : InsertColSpec)
    (inp : InsertInputVal) : Option (String × Val) :=
  match inp with
  | .explicit v => some (spec.colName, v)
  | .dbDefault =>
    if spec.isAutoPk then
      some (spec.colName, dbConv spec.colName (dbGen spec.colName))
    else
      match spec.defaultKind with
      | .none => some (spec.colName, .null)
      | .constLit c => some (spec.colName, c)
      | .constNull true => some (spec.colName, .null)
      | .constNull false => none
      | .nowExpr true => some (spec.colName, dbConv spec.colName (dbGen spec.colName))
      | .nowExpr false => none
      | .otherExpr => none

def hydratePlannedRow
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (specs : List (InsertColSpec × InsertInputVal)) : Option (List (String × Val)) :=
  specs.mapM (fun (s, inp) => hydratePlannedCol dbGen dbConv (planSingleInsertCol s inp))

def djangoInsertRowResult
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (specs : List (InsertColSpec × InsertInputVal)) : Option (List (String × Val)) :=
  specs.mapM (fun (s, inp) => djangoInsertColResult dbGen dbConv s inp)

/-! ### 2. `FileField` Write Guard Soundness -/

inductive FileWriteContext where
  | saveOrCreate
  | querysetUpdate
  deriving DecidableEq, Repr

inductive FileWriteInput where
  | nullVal
  | strPath (path : String)
  | committedFieldFile (name : Option String) (hasFileObj : Bool)
  | uncommittedFieldFile (name : Option String) (hasFileObj : Bool)
  | rawUploadFile (name : Option String)
  deriving DecidableEq, Repr

inductive DjangoFileAction where
  | pureDbBind (val : Option String)
  | saveToStorage
  | raiseFieldError
  deriving DecidableEq, Repr

/-- Exact Django 6.0.11 `FileField.pre_save` + `get_prep_value` action classification. -/
def djangoFileWriteAction (ctx : FileWriteContext) (inp : FileWriteInput) : DjangoFileAction :=
  match ctx, inp with
  | .saveOrCreate, .nullVal => .pureDbBind (some "")
  | .querysetUpdate, .nullVal => .pureDbBind none
  | _, .strPath p => .pureDbBind (some p)
  | _, .committedFieldFile none true => .raiseFieldError
  | _, .committedFieldFile name _ => .pureDbBind (some (name.getD ""))
  | _, .uncommittedFieldFile none true => .raiseFieldError
  | _, .uncommittedFieldFile _ _ => .saveToStorage
  | _, .rawUploadFile none => .raiseFieldError
  | _, .rawUploadFile (some _) => .saveToStorage

/-- Stochelo native `FileField` write guard: returns `some dbVal` iff pure native bind is sound. -/
def stocheloFileWriteGuard (ctx : FileWriteContext) (inp : FileWriteInput) : Option (Option String) :=
  match ctx, inp with
  | .saveOrCreate, .nullVal => some (some "")
  | .querysetUpdate, .nullVal => some none
  | _, .strPath p => some (some p)
  | _, .committedFieldFile none true => none
  | _, .committedFieldFile name _ => some (some (name.getD ""))
  | _, .uncommittedFieldFile _ _ => none
  | _, .rawUploadFile _ => none

/-! ### 3. Hybrid Direct-Wire Converter Path -/

inductive HybridColKind where
  | wireNative (tag : WireCoercionTag)
  | customConverted (rawTag : WireCoercionTag) (convId : Nat)
  | unsupported
  deriving DecidableEq, Repr

def hybridColRustTag : HybridColKind → Option WireCoercionTag
  | .wireNative tag => some tag
  | .customConverted rawTag _ => some rawTag
  | .unsupported => none

def applyOptionalConv
    (convEnv : Nat → RichWireVal → RichWireVal)
    (kind : HybridColKind)
    (v : RichWireVal) : RichWireVal :=
  match kind with
  | .customConverted _ cid => convEnv cid v
  | _ => v

/-- Hybrid direct-wire cell execution: Rust decodes cell, then Python applies only custom converters. -/
def execHybridWireCell
    (convEnv : Nat → RichWireVal → RichWireVal)
    (kind : HybridColKind)
    (raw : RawWireCell) : Option RichWireVal := do
  let tag ← hybridColRustTag kind
  let decoded ← decodeRichWireCell tag raw
  pure (applyOptionalConv convEnv kind decoded)

/-- Reference DBAPI + Django `SQLCompiler.apply_converters` execution for an admissible column. -/
def execDbapiCell
    (convEnv : Nat → RichWireVal → RichWireVal)
    (kind : HybridColKind)
    (raw : RawWireCell) : Option RichWireVal :=
  match kind with
  | .wireNative tag => decodeRichWireCell tag raw
  | .customConverted rawTag cid =>
    (decodeRichWireCell rawTag raw).map (convEnv cid)
  | .unsupported => none

def execHybridWireRow
    (convEnv : Nat → RichWireVal → RichWireVal)
    (cols : List (HybridColKind × RawWireCell)) : Option (List RichWireVal) :=
  cols.mapM (fun (k, c) => execHybridWireCell convEnv k c)

def execDbapiRow
    (convEnv : Nat → RichWireVal → RichWireVal)
    (cols : List (HybridColKind × RawWireCell)) : Option (List RichWireVal) :=
  cols.mapM (fun (k, c) => execDbapiCell convEnv k c)

/-! ### 4. Cascade `to_field` Matching and `SET(callable)` Guard -/

/-- Whether a parent row matches a child FK referencing `targetCol` (PK or non-PK `to_field`). -/
def matchesParentTarget (parentTargetVal : Option Val) (childFkVal : Option Val) : Bool :=
  match parentTargetVal, childFkVal with
  | some pv, some cv => pv == cv
  | _, _ => false

/-- Number of invocations of `SET(callable)` on a single batch of child rows. -/
def setCallableInvocations (matchingChildCount : Nat) : Nat :=
  if matchingChildCount == 0 then 0 else 1

end Stochelo
