import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.WireRichTypes

namespace Stochelo

/-- Lookup chosen by the single-kwarg fast filter path (`with_simple_eq_filter`):
maps SQL NULL (`None`) directly to `Lookup.isNull true` and non-null primitive
values to `Lookup.exact v`. -/
def fastSimpleEqLookup : Val → Lookup
  | .null => .isNull true
  | other => .exact other

/-- Filter tree produced by `NativeQueryPlan.with_simple_eq_filter` on a single
column with value `v` and negation flag `negate`. -/
def fastSimpleEqFilter (col : String) (v : Val) (negate : Bool) : FilterNode :=
  let atom := FilterNode.atom col (fastSimpleEqLookup v)
  if negate then .not atom else atom

/-- Reference filter tree produced by full `build_native_filter` for a single
exact-lookup keyword argument `col=v` (positive or negated). -/
def fullExactFilter (col : String) (v : Val) (negate : Bool) : FilterNode :=
  let atom := FilterNode.atom col (.exact v)
  if negate then .not atom else atom

/-- Concrete field metadata relevant to single-field `order_by` fast routing. -/
structure OrderFieldMeta where
  lookupName : String
  column : String
  fieldName : String
  isForeignKey : Bool
  deriving DecidableEq, Repr

/-- Single compiled `ORDER BY` term over a concrete column. -/
structure OrderColTerm where
  column : String
  descending : Bool
  deriving DecidableEq, Repr

/-- Input item to `QuerySet.order_by(...)`. -/
inductive OrderInput where
  | strField (raw : String)
  | exprItem
  deriving DecidableEq, Repr

/-- Parse leading `-` / `+` direction markers matching `build_native_order_by`. -/
def parseOrderMarker (s : String) : String × Bool :=
  let desc := s.startsWith "-"
  let afterMinus := if desc then (s.drop 1).toString else s
  let raw := if afterMinus.startsWith "+" then (afterMinus.drop 1).toString else afterMinus
  (raw, desc)

/-- Resolve a plain single-segment non-FK field name in a model schema. -/
def findOrderField (fields : List OrderFieldMeta) (raw : String) : Option OrderFieldMeta :=
  fields.find? (fun f => f.lookupName == raw)

/-- True iff a string contains the Django relation-separator `"__"`. -/
def hasDoubleUnderscoreChars : List Char → Bool
  | '_' :: '_' :: _ => true
  | _ :: rest => hasDoubleUnderscoreChars rest
  | [] => false

def hasDoubleUnderscore (s : String) : Bool :=
  hasDoubleUnderscoreChars s.toList

/-- Guard predicate enabling the single-field fast `order_by` path. -/
def eligibleFastSingleOrder
    (fields : List OrderFieldMeta)
    (hasAnnotations hasGroupBy hasOuterRef : Bool)
    (s : String) : Bool :=
  if hasAnnotations || hasGroupBy || hasOuterRef || s.isEmpty || s == "?" || hasDoubleUnderscore s then
    false
  else
    let (raw, _) := parseOrderMarker s
    match findOrderField fields raw with
    | some spec => !(spec.isForeignKey && raw == spec.fieldName)
    | none => false

/-- Fast `order_by` path for 0 or 1 concrete column arguments. -/
def fastOrderBy
    (fields : List OrderFieldMeta)
    (hasAnnotations hasGroupBy hasOuterRef : Bool)
    (inputs : List OrderInput) : Option (List OrderColTerm) :=
  match inputs with
  | [] =>
    if !hasOuterRef then some [] else none
  | [.strField s] =>
    if eligibleFastSingleOrder fields hasAnnotations hasGroupBy hasOuterRef s then
      let (raw, desc) := parseOrderMarker s
      match findOrderField fields raw with
      | some spec => some [{ column := spec.column, descending := desc }]
      | none => none
    else
      none
  | _ => none

/-- Full `build_native_order_by` resolution for simple non-joined, non-annotated strings. -/
def fullSimpleOrderBy
    (fields : List OrderFieldMeta)
    (hasAnnotations hasGroupBy hasOuterRef : Bool)
    (inputs : List OrderInput) : Option (List OrderColTerm) :=
  if hasOuterRef then
    none
  else
    match inputs with
    | [] => some []
    | [.strField s] =>
      if hasAnnotations || hasGroupBy || s.isEmpty || s == "?" || hasDoubleUnderscore s then
        none
      else
        let (raw, desc) := parseOrderMarker s
        match findOrderField fields raw with
        | some spec =>
          if spec.isForeignKey && raw == spec.fieldName then none
          else some [{ column := spec.column, descending := desc }]
        | none => none
    | _ => none

/-- Compare two rows under a compiled list of `OrderColTerm`s. -/
def compareRowsByOrder (terms : List OrderColTerm) (r1 r2 : Row) : Ordering :=
  match terms with
  | [] => .eq
  | t :: rest =>
    let baseCmp :=
      match Val.cmpNonNull (r1 t.column) (r2 t.column) with
      | some o => o
      | none => .eq
    let dirCmp :=
      if t.descending then
        match baseCmp with
        | .lt => .gt
        | .eq => .eq
        | .gt => .lt
      else
        baseCmp
    match dirCmp with
    | .eq => compareRowsByOrder rest r1 r2
    | other => other

/-- Signal receiver list matching Django's `Signal.receivers`: `none` models a
wildcard receiver (`sender=None`), `some s` models a receiver registered for `s`. -/
structure SignalSpec where
  receivers : List (Option String)
  deriving DecidableEq, Repr

/-- Reference Django `Signal.has_listeners(sender)` semantics. -/
def signalHasListeners (sig : SignalSpec) (sender : String) : Bool :=
  sig.receivers.any (fun r => r == none || r == some sender)

/-- Hot-path short-circuit check `bool(sig.receivers) and sig.has_listeners(sender)`. -/
def fastSignalHasListeners (sig : SignalSpec) (sender : String) : Bool :=
  !sig.receivers.isEmpty && signalHasListeners sig sender

/-- Reference native hydration eligibility predicate (`can_hydrate_model_natively`). -/
def canHydrateNativeFull
    (standardModelMethods : Bool)
    (preInit postInit : SignalSpec)
    (sender : String) : Bool :=
  standardModelMethods &&
  !signalHasListeners preInit sender &&
  !signalHasListeners postInit sender

/-- Hot-path native hydration eligibility predicate with empty receiver short-circuit. -/
def canHydrateNativeFast
    (standardModelMethods : Bool)
    (preInit postInit : SignalSpec)
    (sender : String) : Bool :=
  standardModelMethods &&
  !fastSignalHasListeners preInit sender &&
  !fastSignalHasListeners postInit sender

/-- Reference fast direct create eligibility predicate (`can_fast_direct_create`). -/
def canFastDirectCreateFull
    (customDesc standardModelMethods standardSaveMethods autoCreated : Bool)
    (preInit postInit preSave : SignalSpec)
    (sender : String) : Bool :=
  !customDesc &&
  standardModelMethods &&
  standardSaveMethods &&
  !signalHasListeners preInit sender &&
  !signalHasListeners postInit sender &&
  (autoCreated || !signalHasListeners preSave sender)

/-- Hot-path fast direct create eligibility predicate with empty receiver short-circuit. -/
def canFastDirectCreateFast
    (customDesc standardModelMethods standardSaveMethods autoCreated : Bool)
    (preInit postInit preSave : SignalSpec)
    (sender : String) : Bool :=
  !customDesc &&
  standardModelMethods &&
  standardSaveMethods &&
  !fastSignalHasListeners preInit sender &&
  !fastSignalHasListeners postInit sender &&
  (autoCreated || !fastSignalHasListeners preSave sender)

/-- DB-API field converter descriptor returned by `resolve_field_converter`. -/
structure FieldConverterEntry where
  isSqliteBool : Bool
  converterId : Option String
  deriving DecidableEq, Repr

/-- Projection items processed by `_resolve_items_converters` and `_resolve_wire_items_coercions`. -/
inductive ProjectionItem where
  | col (colRef : String)
  | exprColRef (alias : String) (colRef : String) (coerceKind : Option WireCoercionTag)
  | exprComputed (alias : String) (coerceKind : Option WireCoercionTag)
  deriving DecidableEq, Repr

/-- Converter resolution in `_resolve_items_converters` after fixing `F(col_ref)` expressions. -/
def resolveProjectionConverter
    (fieldConv : String → FieldConverterEntry) : ProjectionItem → Option FieldConverterEntry
  | .col colRef => some (fieldConv colRef)
  | .exprColRef _ colRef none => some (fieldConv colRef)
  | .exprColRef _ _ (some _) => none
  | .exprComputed _ _ => none

/-- Direct wire coercion resolution in `_resolve_wire_items_coercions` after fixing `F(col_ref)`. -/
def resolveProjectionWireCoercion
    (d : WireDialect)
    (tz : WireTzState)
    (fieldKind : String → WireFieldKind) : ProjectionItem → Option WireCoercionTag
  | .col colRef => selectFieldWireCoercion d tz (fieldKind colRef)
  | .exprColRef _ colRef none => selectFieldWireCoercion d tz (fieldKind colRef)
  | .exprColRef _ _ (some tag) => some tag
  | .exprComputed _ tag => tag

end Stochelo
