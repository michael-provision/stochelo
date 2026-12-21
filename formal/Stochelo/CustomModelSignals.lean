import Stochelo.Semantics
import Stochelo.AutoNowCoercion

namespace Stochelo

inductive HydratedVal where
  | loaded (v : Val)
  | deferred
  deriving DecidableEq, Repr

/-- Expands a loaded subset of concrete column values (in concrete field order) into a
full concrete-field list with `HydratedVal.deferred` placeholders for omitted fields,
matching Django's `Model.from_db`. -/
def expandDeferredValues :
    List String → List String → List Val → List (String × HydratedVal)
  | [], _, _ => []
  | att :: rest, loadedAtts, vals =>
    if loadedAtts.contains att then
      match vals with
      | v :: vs => (att, .loaded v) :: expandDeferredValues rest loadedAtts vs
      | [] => (att, .deferred) :: expandDeferredValues rest loadedAtts []
    else
      (att, .deferred) :: expandDeferredValues rest loadedAtts vals

/-- SQLite boolean coercion applied to a decoded column value prior to `from_db`. -/
def coerceSqliteBool (isBool : Bool) (v : Val) : Val :=
  if isBool then
    match v with
    | .null => .null
    | .int 0 => .bool false
    | .int _ => .bool true
    | .bool b => .bool b
    | other => other
  else
    v

def applyBoolMask : List Bool → List Val → List Val
  | [], vals => vals
  | _, [] => []
  | b :: bs, v :: vs => coerceSqliteBool b v :: applyBoolMask bs vs

/-- Result of hydrating a single `select_related` join target from a row slice. -/
structure RelatedHydrationResult (α : Type) where
  cachedObj : Option α
  fromDbInvoked : Bool
  deriving DecidableEq, Repr

/-- Populates a `select_related` target on a parent object. When the parent itself is absent
(nested nullable hop) or the target primary key is SQL NULL, target `from_db` is never called. -/
def populateSelectRelated
    {α : Type}
    (parentPresent : Bool)
    (targetPk : Val)
    (concreteAtts loadedAtts : List String)
    (boolMask : List Bool)
    (rawVals : List Val)
    (fromDb : List (String × HydratedVal) → α) : RelatedHydrationResult α :=
  if !parentPresent then
    { cachedObj := none, fromDbInvoked := false }
  else if targetPk.isNull then
    { cachedObj := none, fromDbInvoked := false }
  else
    let coerced := applyBoolMask boolMask rawVals
    let expanded := expandDeferredValues concreteAtts loadedAtts coerced
    { cachedObj := some (fromDb expanded), fromDbInvoked := true }

/-- Combined model hydration result (base object, optional related cache, and annotations). -/
structure FullHydratedRow (α β : Type) where
  baseObj : α
  rel : RelatedHydrationResult β
  annotations : List (String × Val)
  deriving DecidableEq, Repr

def djangoModelIterableHydrate
    {α β : Type}
    (baseConcrete baseLoaded : List String)
    (baseDecodedVals : List Val)
    (baseFromDb : List (String × HydratedVal) → α)
    (relPk : Val)
    (relConcrete relLoaded : List String)
    (relDecodedVals : List Val)
    (relFromDb : List (String × HydratedVal) → β)
    (annotations : List (String × Val)) : FullHydratedRow α β :=
  let baseObj := baseFromDb (expandDeferredValues baseConcrete baseLoaded baseDecodedVals)
  let rel : RelatedHydrationResult β :=
    if relPk.isNull then
      { cachedObj := none, fromDbInvoked := false }
    else
      { cachedObj := some (relFromDb (expandDeferredValues relConcrete relLoaded relDecodedVals)),
        fromDbInvoked := true }
  { baseObj := baseObj, rel := rel, annotations := annotations }

def stocheloFromDbHydrate
    {α β : Type}
    (baseConcrete baseLoaded : List String)
    (baseBoolMask : List Bool)
    (baseRawVals : List Val)
    (baseFromDb : List (String × HydratedVal) → α)
    (relPk : Val)
    (relConcrete relLoaded : List String)
    (relBoolMask : List Bool)
    (relRawVals : List Val)
    (relFromDb : List (String × HydratedVal) → β)
    (annBoolMask : List Bool)
    (annPairs : List (String × Val)) : FullHydratedRow α β :=
  let baseCoerced := applyBoolMask baseBoolMask baseRawVals
  let baseObj := baseFromDb (expandDeferredValues baseConcrete baseLoaded baseCoerced)
  let rel := populateSelectRelated true relPk relConcrete relLoaded relBoolMask relRawVals relFromDb
  let coercedAnns :=
    (annPairs.zip annBoolMask).map (fun ((k, v), b) => (k, coerceSqliteBool b v))
  { baseObj := baseObj, rel := rel, annotations := coercedAnns }

/-- Model of a subclass `save()` override that runs custom pre-logic, optionally calls
`super().save()`, and runs custom post-logic. -/
structure CustomSaveHook (σ : Type) where
  customPre : σ → σ
  callsSuper : Bool
  customPost : σ → σ

def execCustomSave {σ : Type} (hook : CustomSaveHook σ) (superSave : σ → σ) (s : σ) : σ :=
  let s1 := hook.customPre s
  let s2 := if hook.callsSuper then superSave s1 else s1
  hook.customPost s2

/-- Capabilities of a model's `_base_manager` relevant to `Model._save_table`. -/
structure BaseManagerSpec where
  customGetQueryset : Bool
  customInsert : Bool
  customUpdate : Bool
  deriving DecidableEq, Repr

inductive SaveWriteKind where
  | insertOnly
  | updateCapable
  deriving DecidableEq, Repr

def baseManagerAllowsNative (mgr : BaseManagerSpec) : SaveWriteKind → Bool
  | .insertOnly => !mgr.customInsert
  | .updateCapable => !mgr.customGetQueryset && !mgr.customInsert && !mgr.customUpdate

/-- Observable events emitted during Django's `Model.save` / `Model.save_base` lifecycle. -/
inductive SaveEvent where
  | preSave (sender : String) (updateFields : Option (List String))
  | fieldPreSave (add : Bool) (stampedVal : Val)
  | dbWrite (isInsert : Bool) (persistedVal : Val)
  | postSave (sender : String) (created : Bool) (updateFields : Option (List String)) (observedVal : Val)
  deriving DecidableEq, Repr

structure SaveLifecycleConfig where
  originModel : String
  concreteAutoCreated : Bool
  updateFields : Option (List String)
  preSaveMutate : Val → Val
  preSaveFails : Bool
  dbWriteFails : Bool
  isInsert : Bool
  autoMode : FieldAutoMode
  inUpdateFields : Bool
  nowVal : Val
  nativeWriteEligible : Bool

structure SaveLifecycleResult where
  succeeded : Bool
  finalVal : Val
  events : List SaveEvent
  deriving DecidableEq, Repr

def applyFieldPreSaveStep (cfg : SaveLifecycleConfig) (curVal : Val) : Val :=
  match cfg.autoMode with
  | .none => curVal
  | .autoNowAdd => if cfg.isInsert then cfg.nowVal else curVal
  | .autoNow => if cfg.isInsert || cfg.inUpdateFields then cfg.nowVal else curVal

/-- Reference Django `Model.save` -> `Model.save_base` -> `Model._save_table` semantics. -/
def execDjangoSaveLifecycle (cfg : SaveLifecycleConfig) (initVal : Val) : SaveLifecycleResult :=
  match cfg.updateFields with
  | some [] =>
    { succeeded := true, finalVal := initVal, events := [] }
  | _ =>
    let preEvents :=
      if cfg.concreteAutoCreated then []
      else [.preSave cfg.originModel cfg.updateFields]
    if cfg.preSaveFails then
      { succeeded := false, finalVal := initVal, events := preEvents }
    else
      let afterPreVal := cfg.preSaveMutate initVal
      let stampedVal := applyFieldPreSaveStep cfg afterPreVal
      let fieldEvents := [.fieldPreSave cfg.isInsert stampedVal]
      if cfg.dbWriteFails then
        { succeeded := false, finalVal := stampedVal, events := preEvents ++ fieldEvents }
      else
        let writeEvents := [.dbWrite cfg.isInsert stampedVal]
        let postEvents :=
          if cfg.concreteAutoCreated then []
          else [.postSave cfg.originModel cfg.isInsert cfg.updateFields stampedVal]
        { succeeded := true,
          finalVal := stampedVal,
          events := preEvents ++ fieldEvents ++ writeEvents ++ postEvents }

/-- Stochelo's native `Model.save` lifecycle, including the `_fallback_after_pre_save` branch
that delegates `_save_table` to Django without re-dispatching `pre_save`. -/
def execStocheloSaveLifecycle (cfg : SaveLifecycleConfig) (initVal : Val) : SaveLifecycleResult :=
  match cfg.updateFields with
  | some [] =>
    { succeeded := true, finalVal := initVal, events := [] }
  | _ =>
    let preEvents :=
      if cfg.concreteAutoCreated then []
      else [.preSave cfg.originModel cfg.updateFields]
    if cfg.preSaveFails then
      { succeeded := false, finalVal := initVal, events := preEvents }
    else
      let afterPreVal := cfg.preSaveMutate initVal
      let runTable (val : Val) : Bool × Val × List SaveEvent :=
        let stampedVal := applyFieldPreSaveStep cfg val
        let fieldEvents := [.fieldPreSave cfg.isInsert stampedVal]
        if cfg.dbWriteFails then
          (false, stampedVal, fieldEvents)
        else
          (true, stampedVal, fieldEvents ++ [.dbWrite cfg.isInsert stampedVal])
      let (ok, stampedVal, tableEvents) :=
        if cfg.nativeWriteEligible then
          runTable afterPreVal
        else
          -- `_fallback_after_pre_save`: calls Django `_save_table` directly without re-running `pre_save`
          runTable afterPreVal
      if !ok then
        { succeeded := false, finalVal := stampedVal, events := preEvents ++ tableEvents }
      else
        let postEvents :=
          if cfg.concreteAutoCreated then []
          else [.postSave cfg.originModel cfg.isInsert cfg.updateFields stampedVal]
        { succeeded := true,
          finalVal := stampedVal,
          events := preEvents ++ tableEvents ++ postEvents }

def isPreSaveEvent : SaveEvent → Bool
  | .preSave _ _ => true
  | _ => false

def isPostSaveEvent : SaveEvent → Bool
  | .postSave _ _ _ _ => true
  | _ => false

def isDbWriteEvent : SaveEvent → Bool
  | .dbWrite _ _ => true
  | _ => false

end Stochelo
