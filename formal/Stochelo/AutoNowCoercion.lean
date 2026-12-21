import Stochelo.Semantics

namespace Stochelo

inductive FieldAutoMode where
  | none
  | autoNowAdd
  | autoNow
  deriving DecidableEq, Repr

inductive DbDefaultKind where
  | none
  | constLit (v : Val)
  | exprNonConst
  deriving DecidableEq, Repr

structure WriteFieldSpec where
  name : String
  autoMode : FieldAutoMode
  pyDefault : Option Val
  dbDefault : DbDefaultKind
  isPk : Bool
  deriving DecidableEq, Repr

/-- Exact Django `DateField/DateTimeField/TimeField.pre_save` semantics on insert (`add = true`)
and update (`add = false`, optionally scoped by `updateFields`). -/
def djangoPreSaveVal
    (spec : WriteFieldSpec)
    (add : Bool)
    (inUpdateFields : Bool)
    (nowVal : Val)
    (currentVal : Val) : Val :=
  match spec.autoMode with
  | .none => currentVal
  | .autoNowAdd => if add then nowVal else currentVal
  | .autoNow => if add || inUpdateFields then nowVal else currentVal

/-- Stochelo's native write resolver for a single field on insert (`create` / `save` insert). -/
def stocheloResolveInsertVal
    (spec : WriteFieldSpec)
    (explicitVal : Option Val)
    (nowVal : Val) : Option Val :=
  match spec.autoMode with
  | .autoNow | .autoNowAdd => some nowVal
  | .none =>
    match explicitVal with
    | some v => some v
    | none =>
      match spec.pyDefault with
      | some d => some d
      | none =>
        match spec.dbDefault with
        | .constLit c => some c
        | .none => some .null
        | .exprNonConst => none

/-- Exact Django insert resolution when all non-constant `db_default` fields fall back. -/
def djangoResolveInsertVal
    (spec : WriteFieldSpec)
    (explicitVal : Option Val)
    (nowVal : Val) : Option Val :=
  let initVal : Option Val :=
    match explicitVal with
    | some v => some v
    | none =>
      match spec.pyDefault with
      | some d => some d
      | none =>
        match spec.dbDefault with
        | .constLit c => some c
        | .none => some .null
        | .exprNonConst => none
  initVal.map (fun v => djangoPreSaveVal spec true true nowVal v)

/-- Whether a field is eligible for native insert without needing DB-evaluated `DEFAULT`. -/
def fieldInsertEligible (spec : WriteFieldSpec) : Bool :=
  match spec.dbDefault with
  | .exprNonConst => false
  | .constLit _ => !spec.isPk
  | .none => true

/-- `update_or_create` update field inclusion: explicit update defaults plus all `auto_now` fields. -/
def updateOrCreateIncludesField (spec : WriteFieldSpec) (inExplicitDefaults : Bool) : Bool :=
  inExplicitDefaults || (spec.autoMode == .autoNow)

/-- Scalar canonicalization for string-like and integer-like Django lookups/writes. -/
inductive InputScalar where
  | rawStr (s : String)
  | textChoice (s : String)
  | uuidStr (canon : String)
  | rawInt (n : Int)
  | intChoice (n : Int)
  | rawBool (b : Bool)
  deriving DecidableEq, Repr

def canonicalizeForStrField : InputScalar → Option String
  | .rawStr s => some s
  | .textChoice s => some s
  | .uuidStr c => some c
  | .rawInt n => some (toString n)
  | .intChoice _ => none
  | .rawBool _ => none

def canonicalizeForIntField : InputScalar → Option Int
  | .rawInt n => some n
  | .intChoice n => some n
  | _ => none

/-- UTC-safe guard for `DateTimeField` extract/trunc transforms under `USE_TZ`. -/
def isDateTimeExtractTzSafe (useTz : Bool) (settingsTz : String) (activeTz : String) : Bool :=
  !useTz || (settingsTz == "UTC" && activeTz == "UTC")

/-- Effective timezone offset minutes used by SQLite/PG when `isDateTimeExtractTzSafe` holds. -/
def effectiveTzOffsetMinutes (useTz : Bool) (settingsTz : String) (activeTz : String) : Option Int :=
  if !useTz then some 0
  else if settingsTz == "UTC" && activeTz == "UTC" then some 0
  else none

end Stochelo
