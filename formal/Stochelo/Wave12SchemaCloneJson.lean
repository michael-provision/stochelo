import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 12 Fast Schema, Clone, Values, and Rust JSON Validation (`Wave12SchemaCloneJson.lean`)

Executable specifications for Wave 12 Branch 3:
1. Two-phase Rust JSON validation (`is_valid_json_value` and `is_valid_const_json`)
   compared to Python reference validation, including exact-vs-subclass handling,
   finite float gating, ancestor cycle rejection, and shared DAG acceptance.
2. Zero-allocation `get_native_schema` caching with copy-based ordering snapshots
   and pre-extracted dependent `Options` invalidation.
3. Django signal receiver cache gating (`sender_receivers_cache` with `NO_RECEIVERS`)
   and immediate invalidation on `connect`, `disconnect`, same-length receiver swap,
   and dead weakref flagging.
4. Template-based `QuerySet` initialization and cloning with ephemeral state reset,
   mutable dictionary isolation, and subclass attribute preservation.
5. Local-concrete-field `values` / `values_list` fast projection equivalence and
   leaf-expression short-circuiting in `materialize_expr_in_iterables`.
-/

/-! ### 1. Rust JSON Validation vs Python Reference -/

inductive PyJsonObj where
  | pyNone
  | pyBool (b : Bool)
  | pyInt (n : Int)
  | pyStr (s : String)
  | pyFloat (finite : Bool)
  | pyList (vid : Nat) (elems : List PyJsonObj)
  | pyTuple (vid : Nat) (elems : List PyJsonObj)
  | pyDict (vid : Nat) (entries : List (PyJsonObj × PyJsonObj))
  | pySubStr (s : String)
  | pySubInt (n : Int)
  | pySubFloat (finite : Bool)
  | pySubList (vid : Nat) (elems : List PyJsonObj)
  | pySubDict (vid : Nat) (entries : List (PyJsonObj × PyJsonObj))
  | pyForbiddenExpr
  | pyOther
  deriving Repr

def pyIsValidJsonKey : PyJsonObj → Bool
  | .pyNone => true
  | .pyBool _ => true
  | .pyInt _ => true
  | .pyStr _ => true
  | .pyFloat fin => fin
  | .pyForbiddenExpr => false
  | .pySubStr _ => true
  | .pySubInt _ => true
  | .pySubFloat fin => fin
  | _ => false

mutual
  def pyIsValidJsonValue (obj : PyJsonObj) (seen : List Nat) : Bool :=
    match obj with
    | .pyNone => true
    | .pyBool _ => true
    | .pyInt _ => true
    | .pyStr _ => true
    | .pyFloat fin => fin
    | .pyForbiddenExpr => false
    | .pyList vid elems =>
      if vid ∈ seen then false else pyIsValidJsonList elems (vid :: seen)
    | .pyTuple vid elems =>
      if vid ∈ seen then false else pyIsValidJsonList elems (vid :: seen)
    | .pyDict vid entries =>
      if vid ∈ seen then false else pyIsValidJsonDict entries (vid :: seen)
    | .pySubList vid elems =>
      if vid ∈ seen then false else pyIsValidJsonList elems (vid :: seen)
    | .pySubDict vid entries =>
      if vid ∈ seen then false else pyIsValidJsonDict entries (vid :: seen)
    | .pySubStr _ => true
    | .pySubInt _ => true
    | .pySubFloat fin => fin
    | .pyOther => false

  def pyIsValidJsonList (elems : List PyJsonObj) (seen : List Nat) : Bool :=
    match elems with
    | [] => true
    | x :: xs => pyIsValidJsonValue x seen && pyIsValidJsonList xs seen

  def pyIsValidJsonDict (entries : List (PyJsonObj × PyJsonObj)) (seen : List Nat) : Bool :=
    match entries with
    | [] => true
    | (k, v) :: rest => pyIsValidJsonKey k && pyIsValidJsonValue v seen && pyIsValidJsonDict rest seen
end

mutual
  def pyIsValidConstJson (obj : PyJsonObj) (seen : List Nat) : Bool :=
    match obj with
    | .pyNone => true
    | .pyBool _ => true
    | .pyInt _ => true
    | .pyStr _ => true
    | .pyFloat fin => fin
    | .pyList vid elems =>
      if vid ∈ seen then false else pyIsValidConstList elems (vid :: seen)
    | .pyTuple vid elems =>
      if vid ∈ seen then false else pyIsValidConstList elems (vid :: seen)
    | .pyDict vid entries =>
      if vid ∈ seen then false else pyIsValidConstDict entries (vid :: seen)
    | _ => false

  def pyIsValidConstList (elems : List PyJsonObj) (seen : List Nat) : Bool :=
    match elems with
    | [] => true
    | x :: xs => pyIsValidConstJson x seen && pyIsValidConstList xs seen

  def pyIsValidConstDict (entries : List (PyJsonObj × PyJsonObj)) (seen : List Nat) : Bool :=
    match entries with
    | [] => true
    | (k, v) :: rest =>
      match k with
      | .pyStr _ => pyIsValidConstJson v seen && pyIsValidConstDict rest seen
      | _ => false
end

inductive ExactOutcome where
  | valid
  | invalid
  | hasNonExact
  deriving DecidableEq, Repr

def rustCheckExactKey (k : PyJsonObj) (strictConst : Bool) : ExactOutcome :=
  match k with
  | .pyStr _ => .valid
  | _ =>
    if strictConst then .invalid
    else
      match k with
      | .pyNone => .valid
      | .pyBool _ => .valid
      | .pyInt _ => .valid
      | .pyFloat fin => if fin then .valid else .invalid
      | .pyTuple _ _ => .invalid
      | _ => .hasNonExact

mutual
  def rustCheckExact (obj : PyJsonObj) (strictConst : Bool) (seen : List Nat) : ExactOutcome :=
    match obj with
    | .pyNone => .valid
    | .pyBool _ => .valid
    | .pyInt _ => .valid
    | .pyStr _ => .valid
    | .pyFloat fin => if fin then .valid else .invalid
    | .pyList vid elems =>
      if vid ∈ seen then .invalid else rustCheckExactList elems strictConst (vid :: seen)
    | .pyTuple vid elems =>
      if vid ∈ seen then .invalid else rustCheckExactList elems strictConst (vid :: seen)
    | .pyDict vid entries =>
      if vid ∈ seen then .invalid else rustCheckExactDict entries strictConst (vid :: seen)
    | _ => if strictConst then .invalid else .hasNonExact

  def rustCheckExactList (elems : List PyJsonObj) (strictConst : Bool) (seen : List Nat) :
      ExactOutcome :=
    match elems with
    | [] => .valid
    | x :: xs =>
      match rustCheckExact x strictConst seen with
      | .valid => rustCheckExactList xs strictConst seen
      | other => other

  def rustCheckExactDict (entries : List (PyJsonObj × PyJsonObj)) (strictConst : Bool)
      (seen : List Nat) : ExactOutcome :=
    match entries with
    | [] => .valid
    | (k, v) :: rest =>
      match rustCheckExactKey k strictConst with
      | .valid =>
        match rustCheckExact v strictConst seen with
        | .valid => rustCheckExactDict rest strictConst seen
        | other => other
      | other => other
end

def rustIsValidJsonValue (obj : PyJsonObj) (seen : List Nat) : Bool :=
  match rustCheckExact obj false seen with
  | .valid => true
  | .invalid => false
  | .hasNonExact => pyIsValidJsonValue obj seen

def rustIsValidConstJson (obj : PyJsonObj) (seen : List Nat) : Bool :=
  rustCheckExact obj true seen == .valid

/-! ### 2. Zero-Allocation Schema Ordering & Dependency Cache -/

inductive OrderingVal where
  | empty
  | ordList (xs : List String)
  | ordTuple (xs : List String)
  deriving DecidableEq, Repr

def OrderingVal.toSeq : OrderingVal → List String
  | .empty => []
  | .ordList xs => xs
  | .ordTuple xs => xs

def OrderingVal.isEmpty : OrderingVal → Bool
  | .empty => true
  | .ordList xs => xs.isEmpty
  | .ordTuple xs => xs.isEmpty

inductive OrderingSnap where
  | noneEmpty
  | snapList (xs : List String)
  | snapTuple (xs : List String)
  deriving DecidableEq, Repr

def snapshotOrdering (o : OrderingVal) : OrderingSnap :=
  match o with
  | .empty => .noneEmpty
  | .ordList [] => .noneEmpty
  | .ordList xs => .snapList xs
  | .ordTuple [] => .noneEmpty
  | .ordTuple xs => .snapTuple xs

def orderingMatchesSnap (cur : OrderingVal) (snap : OrderingSnap) : Bool :=
  match snap with
  | .noneEmpty => cur.isEmpty
  | .snapList xs => cur == .ordList xs
  | .snapTuple xs => cur == .ordTuple xs

def orderingDepsValid (env : Nat → OrderingVal) (deps : List (Nat × OrderingSnap)) : Bool :=
  deps.all (fun (mid, snap) => orderingMatchesSnap (env mid) snap)

structure SchemaValue where
  selfSeq : List String
  depSeqs : List (Nat × List String)
  deriving DecidableEq, Repr

def buildSchemaFromEnv (env : Nat → OrderingVal) (modelId : Nat) (depIds : List Nat) : SchemaValue :=
  { selfSeq := (env modelId).toSeq
    depSeqs := depIds.map (fun d => (d, (env d).toSeq)) }

structure SchemaCacheEntry where
  schema : SchemaValue
  ordSnap : OrderingSnap
  deps : List (Nat × OrderingSnap)
  deriving DecidableEq, Repr

def mkSchemaCacheEntry (env : Nat → OrderingVal) (modelId : Nat) (depIds : List Nat) :
    SchemaCacheEntry :=
  { schema := buildSchemaFromEnv env modelId depIds
    ordSnap := snapshotOrdering (env modelId)
    deps := depIds.map (fun d => (d, snapshotOrdering (env d))) }

def getNativeSchemaCached (env : Nat → OrderingVal) (modelId : Nat) (depIds : List Nat)
    (cached : Option SchemaCacheEntry) : SchemaValue :=
  match cached with
  | some e =>
    if orderingMatchesSnap (env modelId) e.ordSnap && orderingDepsValid env e.deps then
      e.schema
    else
      buildSchemaFromEnv env modelId depIds
  | none => buildSchemaFromEnv env modelId depIds

/-! ### 3. Signal Cache Invalidation Soundness -/

inductive SigCacheVal where
  | noReceivers
  | hasReceivers
  deriving DecidableEq, Repr

structure SignalState where
  receivers : List (Nat × Option Nat)
  useCaching : Bool
  deadReceivers : Bool
  senderCache : List (Nat × SigCacheVal)
  deriving DecidableEq, Repr

def receiverMatches (entry : Nat × Option Nat) (modelId : Nat) : Bool :=
  match entry.2 with
  | none => true
  | some s => s == modelId

def signalHasListenersRef (s : SignalState) (modelId : Nat) : Bool :=
  s.receivers.any (fun r => receiverMatches r modelId)

def lookupSigCache (cache : List (Nat × SigCacheVal)) (modelId : Nat) : Option SigCacheVal :=
  match cache with
  | [] => none
  | (m, v) :: rest => if m == modelId then some v else lookupSigCache rest modelId

def signalHasListenersFast (s : SignalState) (modelId : Nat) : Bool :=
  if s.receivers.isEmpty then
    false
  else if s.useCaching && !s.deadReceivers then
    match lookupSigCache s.senderCache modelId with
    | some .noReceivers => false
    | _ => signalHasListenersRef s modelId
  else
    signalHasListenersRef s modelId

def CacheCoherent (s : SignalState) : Prop :=
  ∀ m, lookupSigCache s.senderCache m = some .noReceivers →
    signalHasListenersRef s m = false

def signalConnect (s : SignalState) (recvId : Nat) (sender : Option Nat) : SignalState :=
  let key := (recvId, sender)
  let nextRecvs := if s.receivers.contains key then s.receivers else s.receivers ++ [key]
  { s with receivers := nextRecvs, senderCache := [] }

def signalDisconnect (s : SignalState) (recvId : Nat) (sender : Option Nat) : SignalState :=
  let key := (recvId, sender)
  { s with receivers := s.receivers.filter (fun r => r != key), senderCache := [] }

def signalFlagDead (s : SignalState) : SignalState :=
  { s with deadReceivers := true }

/-! ### 4. QuerySet Template Init & Clone State Isolation -/

structure W12QsMutableMaps where
  joins : List String
  annotations : List String
  filteredRels : List String
  deriving DecidableEq, Repr

structure W12CloneQsState where
  modelId : Nat
  dbAlias : Option String
  resultCache : Option (List Nat)
  djangoQuery : Option Nat
  prefetchDone : Bool
  deferNextFilter : Bool
  deferredFilter : Option Nat
  stickyFilter : Bool
  nativePlanId : Nat
  nativeOpsLen : Nat
  hasJoinsBit : Bool
  hasAnnotationsBit : Bool
  hasFilteredRelsBit : Bool
  fallbackReason : Option String
  maps : W12QsMutableMaps
  extraAttrs : List (String × Nat)
  deriving DecidableEq, Repr

def initQsFromTemplate (modelId basePlanId : Nat) (usingDb : Option String)
    (preExistingExtra : List (String × Nat)) : W12CloneQsState :=
  { modelId := modelId
    dbAlias := usingDb
    resultCache := none
    djangoQuery := none
    prefetchDone := false
    deferNextFilter := false
    deferredFilter := none
    stickyFilter := false
    nativePlanId := basePlanId
    nativeOpsLen := 0
    hasJoinsBit := false
    hasAnnotationsBit := false
    hasFilteredRelsBit := false
    fallbackReason := none
    maps := { joins := [], annotations := [], filteredRels := [] }
    extraAttrs := preExistingExtra }

def cloneNativeQs (src : W12CloneQsState) (nextPlanId nextOpsLen : Nat) : W12CloneQsState :=
  { src with
    nativePlanId := nextPlanId
    nativeOpsLen := nextOpsLen
    resultCache := none
    djangoQuery := none
    prefetchDone := false
    deferNextFilter := false
    deferredFilter := none
    fallbackReason := none
    maps := {
      joins := if src.hasJoinsBit then src.maps.joins else src.maps.joins
      annotations := if src.hasAnnotationsBit then src.maps.annotations else src.maps.annotations
      filteredRels := if src.hasFilteredRelsBit then src.maps.filteredRels else src.maps.filteredRels
    } }

/-! ### 5. Local Concrete Field Values Projection & Leaf Expression Materialization -/

structure LocalFieldSpec where
  lookupName : String
  column : String
  deriving DecidableEq, Repr

structure ValuesQueryCtx where
  isMti : Bool
  hasAnnotations : Bool
  hasFilteredRels : Bool
  hasOuterRef : Bool
  hasAggAnnotations : Bool
  hasGroupBy : Bool
  localFields : List LocalFieldSpec
  deriving DecidableEq, Repr

def findLocalCol (fields : List LocalFieldSpec) (name : String) : Option String :=
  match fields with
  | [] => none
  | f :: rest => if f.lookupName == name then some f.column else findLocalCol rest name

def resolveLocalFieldsList (localFields : List LocalFieldSpec) (req : List String) :
    Option (List (String × String)) :=
  match req with
  | [] => some []
  | name :: rest =>
    match findLocalCol localFields name, resolveLocalFieldsList localFields rest with
    | some col, some tail => some ((name, col) :: tail)
    | _, _ => none

def fastLocalValuesProj (ctx : ValuesQueryCtx) (req : List String) :
    Option (List (String × String)) :=
  if ctx.isMti || ctx.hasAnnotations || ctx.hasFilteredRels || ctx.hasOuterRef ||
      ctx.hasAggAnnotations || ctx.hasGroupBy then
    none
  else if req.isEmpty then
    some (ctx.localFields.map (fun f => (f.lookupName, f.column)))
  else
    resolveLocalFieldsList ctx.localFields req

def buildSelectFieldsRef (ctx : ValuesQueryCtx) (req : List String) :
    Option (List (String × String)) :=
  if ctx.hasAnnotations || ctx.hasFilteredRels || ctx.hasOuterRef ||
      ctx.hasAggAnnotations || ctx.hasGroupBy || ctx.isMti then
    none
  else if req.isEmpty then
    some (ctx.localFields.map (fun f => (f.lookupName, f.column)))
  else
    resolveLocalFieldsList ctx.localFields req

inductive SimpleExpr where
  | leafF (name : String)
  | leafValue (v : Int)
  | leafCol (col : String)
  | leafStar
  | qInGen (items : List Int) (materialized : Bool)
  | aggExpr (flt : Option SimpleExpr) (srcs : List SimpleExpr)
  | combined (lhs rhs : SimpleExpr)
  deriving Repr

def SimpleExpr.isLeaf : SimpleExpr → Bool
  | .leafF _ => true
  | .leafValue _ => true
  | .leafCol _ => true
  | .leafStar => true
  | _ => false

mutual
  def materializeExprRef : SimpleExpr → SimpleExpr × Bool
    | .leafF s => (.leafF s, false)
    | .leafValue v => (.leafValue v, false)
    | .leafCol c => (.leafCol c, false)
    | .leafStar => (.leafStar, false)
    | .qInGen items mat =>
      if mat then (.qInGen items true, false) else (.qInGen items true, true)
    | .aggExpr flt srcs =>
      let (flt', fc) :=
        match flt with
        | none => (none, false)
        | some f =>
          let (f', c) := materializeExprRef f
          (some f', c)
      let (srcs', sc) := materializeExprListRef srcs
      (.aggExpr flt' srcs', fc || sc)
    | .combined l r =>
      let (l', lc) := materializeExprRef l
      let (r', rc) := materializeExprRef r
      (.combined l' r', lc || rc)

  def materializeExprListRef : List SimpleExpr → List SimpleExpr × Bool
    | [] => ([], false)
    | x :: xs =>
      let (x', xc) := materializeExprRef x
      let (xs', xsc) := materializeExprListRef xs
      (x' :: xs', xc || xsc)
end

mutual
  def materializeExprFast (e : SimpleExpr) : SimpleExpr × Bool :=
    if e.isLeaf then
      (e, false)
    else
      match e with
      | .qInGen items mat =>
        if mat then (.qInGen items true, false) else (.qInGen items true, true)
      | .aggExpr none [] => (.aggExpr none [], false)
      | .aggExpr none [s] =>
        if s.isLeaf then (.aggExpr none [s], false)
        else
          let (s', sc) := materializeExprFast s
          (.aggExpr none [s'], sc)
      | .aggExpr flt srcs =>
        let (flt', fc) :=
          match flt with
          | none => (none, false)
          | some f =>
            let (f', c) := materializeExprFast f
            (some f', c)
        let (srcs', sc) := materializeExprListFast srcs
        (.aggExpr flt' srcs', fc || sc)
      | .combined l r =>
        let (l', lc) := materializeExprFast l
        let (r', rc) := materializeExprFast r
        (.combined l' r', lc || rc)
      | _ => (e, false)

  def materializeExprListFast : List SimpleExpr → List SimpleExpr × Bool
    | [] => ([], false)
    | x :: xs =>
      let (x', xc) := if x.isLeaf then (x, false) else materializeExprFast x
      let (xs', xsc) := materializeExprListFast xs
      (x' :: xs', xc || xsc)
end

end Stochelo
