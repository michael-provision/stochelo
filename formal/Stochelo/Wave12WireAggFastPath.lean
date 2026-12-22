import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 12 Wire Hot Path, Timezone Cache, and Fused `exec_plan_aggregate` (`Wave12WireAggFastPath.lean`)

Executable specifications for Wave 12 Branch 2:
1. Timezone cache key fast path (`_wire_tz_cache_key`) and PostgreSQL session
   timezone synchronization across `SELECT set_config('TimeZone', ...)`,
   `SET [LOCAL] TIME ZONE`, `RESET TIME ZONE`, `COMMIT`, and `ROLLBACK`.
2. Per-query `tz_key` hoisting and bounded per-schema item coercion cache
   equivalence and stale-entry prevention.
3. Fused single-crossing `exec_plan_aggregate` refinement against legacy
   `compile_aggregate_items` + `exec_aggregate`, including `elide_empty`
   short-circuiting, standard-field `DeferredDbPrep` unwrapping, and error parity.
4. Direct-plan routing soundness for `is_debug_or_logged`, upsert lookup
   (`exec_plan_get_pk` vs `exec_plan_models` under `FOR UPDATE` and custom
   converters), `exec_plan_count`, and `exec_plan_get_pk_rows`.
-/

/-! ### 1. Timezone Cache Key and PostgreSQL Session Timezone Tracking -/

inductive W12Vendor where
  | sqlite
  | postgres
  | other
  deriving DecidableEq, Repr

inductive W12DtCoerce where
  | naive
  | utc
  deriving DecidableEq, Repr

inductive W12TzKey where
  | sqliteNoTz
  | sqliteUtc
  | pgNoTzUtc
  | pgUtc
  | pgNoTzOther (connTz sessTz : String)
  | pgTzNonUtc (connTz curTz sessTz : String)
  | general (v : W12Vendor) (useTz : Bool) (connTz curTz : String)
  deriving DecidableEq, Repr

structure W12TzEnv where
  vendor : W12Vendor
  useTz : Bool
  defaultTz : String
  activeOverride : Option String
  connTz : String
  connSettingsTzNone : Bool
  isUnifiedPg : Bool
  pgSessionTz : String
  pgSessionTzIsUtc : Bool
  deriving DecidableEq, Repr

def W12TzEnv.effectiveCurTz (env : W12TzEnv) : String :=
  match env.activeOverride with
  | some tz => tz
  | none => env.defaultTz

def W12TzEnv.WellFormed (env : W12TzEnv) : Prop :=
  env.pgSessionTzIsUtc = (env.pgSessionTz == "UTC") ∧
    (env.useTz = true → env.connSettingsTzNone = true → env.connTz = "UTC") ∧
    (env.useTz = false → env.connSettingsTzNone = true → env.defaultTz = "UTC" → env.connTz = "UTC")

def tzKeyRef (env : W12TzEnv) : W12TzKey :=
  if !env.useTz then
    match env.vendor with
    | .sqlite => .sqliteNoTz
    | .postgres =>
      if env.isUnifiedPg then
        if env.pgSessionTz == "UTC" && env.connTz == "UTC" then
          .pgNoTzUtc
        else
          .pgNoTzOther env.connTz env.pgSessionTz
      else if env.connTz == "UTC" then
        .pgNoTzUtc
      else
        .general .postgres false env.connTz ""
    | .other => .general .other false "" ""
  else
    let curTz := env.effectiveCurTz
    match env.vendor with
    | .sqlite =>
      if env.connTz == "UTC" && curTz == "UTC" then
        .sqliteUtc
      else
        .general .sqlite true env.connTz curTz
    | .postgres =>
      if env.isUnifiedPg && env.pgSessionTz != "UTC" then
        .pgTzNonUtc env.connTz curTz env.pgSessionTz
      else if env.connTz == "UTC" && curTz == "UTC" then
        .pgUtc
      else
        .general .postgres true env.connTz curTz
    | .other => .general .other true env.connTz curTz

def tzKeyFast (env : W12TzEnv) : W12TzKey :=
  if !env.useTz then
    match env.vendor with
    | .sqlite => .sqliteNoTz
    | .postgres =>
      if env.isUnifiedPg then
        if env.pgSessionTzIsUtc && env.defaultTz == "UTC" && env.connSettingsTzNone then
          .pgNoTzUtc
        else if env.pgSessionTzIsUtc && env.connTz == "UTC" then
          .pgNoTzUtc
        else
          .pgNoTzOther env.connTz (if env.pgSessionTzIsUtc then "UTC" else env.pgSessionTz)
      else if env.connTz == "UTC" then
        .pgNoTzUtc
      else
        .general .postgres false env.connTz ""
    | .other => .general .other false "" ""
  else
    let fastUtc :=
      env.activeOverride.isNone && env.defaultTz == "UTC" &&
        (env.connTz == "UTC" || env.connSettingsTzNone)
    if fastUtc then
      match env.vendor with
      | .sqlite => .sqliteUtc
      | .postgres =>
        if !env.isUnifiedPg || env.pgSessionTzIsUtc then
          .pgUtc
        else
          .pgTzNonUtc "UTC" "UTC" env.pgSessionTz
      | .other => .general .other true "UTC" "UTC"
    else
      let curTz := env.effectiveCurTz
      match env.vendor with
      | .sqlite =>
        if env.connTz == "UTC" && curTz == "UTC" then
          .sqliteUtc
        else
          .general .sqlite true env.connTz curTz
      | .postgres =>
        if env.isUnifiedPg && !env.pgSessionTzIsUtc then
          .pgTzNonUtc env.connTz curTz env.pgSessionTz
        else if env.connTz == "UTC" && curTz == "UTC" then
          .pgUtc
        else
          .general .postgres true env.connTz curTz
      | .other => .general .other true env.connTz curTz

def datetimeCoercion : W12TzKey → Option W12DtCoerce
  | .sqliteUtc => some .utc
  | .pgUtc => some .utc
  | .sqliteNoTz => some .naive
  | .pgNoTzUtc => some .naive
  | .pgNoTzOther _ _ => none
  | .pgTzNonUtc _ _ _ => none
  | .general v useTz connTz curTz =>
    if !useTz then
      match v with
      | .postgres => none
      | _ => some .naive
    else if connTz == "UTC" && curTz == "UTC" then
      some .utc
    else
      none

structure PgTzState where
  serverTz : String
  tzIsUtc : Bool
  inTx : Bool
  tzChangedInTx : Bool
  preTxTz : String
  defaultServerTz : String
  deriving DecidableEq, Repr

def PgTzState.Synced (s : PgTzState) : Prop :=
  s.tzIsUtc = (s.serverTz == "UTC")

inductive PgTzStmt where
  | setConfigTz (newTz : String) (isLocal : Bool)
  | setTz (newTz : String)
  | setLocalTz (newTz : String)
  | resetTz
  | otherQuery
  | beginTx
  | commitTx
  | rollbackTx
  deriving DecidableEq, Repr

def sqlMayChangeTimezone : PgTzStmt → Bool
  | .setConfigTz _ _ => true
  | .setTz _ => true
  | .setLocalTz _ => true
  | .resetTz => true
  | .otherQuery => false
  | .beginTx => false
  | .commitTx => false
  | .rollbackTx => false

def pgTzStep (s : PgTzState) (stmt : PgTzStmt) : PgTzState :=
  match stmt with
  | .setConfigTz newTz _ =>
    { s with
      serverTz := newTz
      tzIsUtc := (newTz == "UTC")
      tzChangedInTx := s.tzChangedInTx || s.inTx }
  | .setTz newTz =>
    { s with
      serverTz := newTz
      tzIsUtc := (newTz == "UTC")
      tzChangedInTx := s.tzChangedInTx || s.inTx }
  | .setLocalTz newTz =>
    if s.inTx then
      { s with
        serverTz := newTz
        tzIsUtc := (newTz == "UTC")
        tzChangedInTx := true }
    else
      s
  | .resetTz =>
    { s with
      serverTz := s.defaultServerTz
      tzIsUtc := (s.defaultServerTz == "UTC")
      tzChangedInTx := s.tzChangedInTx || s.inTx }
  | .otherQuery => s
  | .beginTx =>
    if s.inTx then s
    else { s with inTx := true, preTxTz := s.serverTz, tzChangedInTx := false }
  | .commitTx =>
    if !s.inTx then s
    else
      let finalTz := s.serverTz
      { s with
        inTx := false
        tzChangedInTx := false
        serverTz := finalTz
        tzIsUtc := (finalTz == "UTC") }
  | .rollbackTx =>
    if !s.inTx then s
    else
      let finalTz := if s.tzChangedInTx then s.preTxTz else s.serverTz
      { s with
        inTx := false
        tzChangedInTx := false
        serverTz := finalTz
        tzIsUtc := (finalTz == "UTC") }

/-! ### 2. Per-Query `tz_key` Hoisting and Bounded Item Coercion Cache -/

inductive W12ColSpec where
  | intCol
  | strCol
  | boolCol
  | uuidCol
  | datetimeCol
  | decimalCol (places : Nat)
  | customCol
  deriving DecidableEq, Repr

inductive W12CoerceCode where
  | noneCode
  | boolCode
  | uuidCode
  | dtNaiveCode
  | dtUtcCode
  | decimalCode (places : Nat)
  deriving DecidableEq, Repr

def resolveSingleCol (k : W12TzKey) : W12ColSpec → Option W12CoerceCode
  | .intCol => some .noneCode
  | .strCol => some .noneCode
  | .boolCol => some .boolCode
  | .uuidCol => some .uuidCode
  | .datetimeCol =>
    match datetimeCoercion k with
    | some .naive => some .dtNaiveCode
    | some .utc => some .dtUtcCode
    | none => none
  | .decimalCol p => some (.decimalCode p)
  | .customCol => none

def resolveColsPerCol (env : W12TzEnv) : List W12ColSpec → Option (List W12CoerceCode)
  | [] => some []
  | c :: rest =>
    let k := tzKeyFast env
    match resolveSingleCol k c, resolveColsPerCol env rest with
    | some code, some codes => some (code :: codes)
    | _, _ => none

def resolveColsWithKey (k : W12TzKey) : List W12ColSpec → Option (List W12CoerceCode)
  | [] => some []
  | c :: rest =>
    match resolveSingleCol k c, resolveColsWithKey k rest with
    | some code, some codes => some (code :: codes)
    | _, _ => none

def resolveColsHoisted (env : W12TzEnv) (cols : List W12ColSpec) : Option (List W12CoerceCode) :=
  let k := tzKeyFast env
  resolveColsWithKey k cols

structure W12ItemsCacheKey where
  itemsSig : List W12ColSpec
  joinsSig : Nat
  tzKey : W12TzKey
  deriving DecidableEq, Repr

structure W12CoercionCache where
  entries : List (W12ItemsCacheKey × Option (List W12CoerceCode))
  maxCap : Nat
  deriving DecidableEq, Repr

def W12CoercionCache.lookup
    (cache : W12CoercionCache)
    (key : W12ItemsCacheKey) : Option (Option (List W12CoerceCode)) :=
  match cache.entries.find? (fun p => p.1 == key) with
  | some (_, v) => some v
  | none => none

def W12CoercionCache.insert
    (cache : W12CoercionCache)
    (key : W12ItemsCacheKey)
    (val : Option (List W12CoerceCode)) : W12CoercionCache :=
  let base :=
    if cache.entries.length ≥ cache.maxCap then []
    else cache.entries
  { cache with entries := (key, val) :: base }

def W12CoercionCache.Consistent (cache : W12CoercionCache) : Prop :=
  ∀ key val,
    (key, val) ∈ cache.entries →
    val = resolveColsWithKey key.tzKey key.itemsSig

/-! ### 3. Fused `exec_plan_aggregate` Refinement and `DeferredDbPrep` Unwrap -/

inductive W12AggParam where
  | prim (v : Int)
  | deferredStd (v : Int)
  | deferredNonStd
  | naiveDt (v : Int)
  deriving DecidableEq, Repr

def W12AggParam.isRustDirect (p : W12AggParam) : Bool :=
  match p with
  | .prim _ => true
  | .deferredStd _ => true
  | .deferredNonStd => false
  | .naiveDt _ => false

def unwrapAggParam (p : W12AggParam) (vendor : W12Vendor) (pgGuardNaiveDt : Bool) : Option Int :=
  match p with
  | .prim v => some v
  | .deferredStd v => some v
  | .deferredNonStd => none
  | .naiveDt v =>
    match vendor with
    | .sqlite => some v
    | .postgres => if pgGuardNaiveDt then none else some v
    | .other => none

def unwrapAggParams (ps : List W12AggParam) (vendor : W12Vendor) (pgGuardNaiveDt : Bool) :
    Option (List Int) :=
  match ps with
  | [] => some []
  | p :: rest =>
    match unwrapAggParam p vendor pgGuardNaiveDt, unwrapAggParams rest vendor pgGuardNaiveDt with
    | some v, some vs => some (v :: vs)
    | _, _ => none

structure W12AggRouteEnv where
  directDriverEnabled : Bool
  isUnifiedConn : Bool
  isDebugOrLogged : Bool
  hasExecuteWrappers : Bool
  coercionsSupported : Bool
  vendor : W12Vendor
  pgGuardNaiveDt : Bool
  deriving DecidableEq, Repr

def canUseFusedAgg (env : W12AggRouteEnv) : Bool :=
  env.directDriverEnabled
    && env.isUnifiedConn
    && !env.isDebugOrLogged
    && !env.hasExecuteWrappers
    && env.coercionsSupported

structure W12AggPlan where
  isKnownEmpty : Bool
  elideEmpty : Bool
  params : List W12AggParam
  emptyDefaults : List (Option Int)
  deriving DecidableEq, Repr

inductive W12AggOutcome where
  | ok (vals : List (Option Int)) (emptyShortCircuit : Bool) (wireIncremented : Bool)
  | err (msg : String)
  deriving DecidableEq, Repr

structure W12AggOracle where
  execWire : List Int → Except String (List (Option Int))
  execCursor : List W12AggParam → Except String (List (Option Int))

def W12AggOracle.Consistent (o : W12AggOracle) (env : W12AggRouteEnv) : Prop :=
  ∀ ps ws,
    unwrapAggParams ps env.vendor env.pgGuardNaiveDt = some ws →
    o.execWire ws = o.execCursor ps

def execAggViaCursor (o : W12AggOracle) (p : W12AggPlan) : W12AggOutcome :=
  match o.execCursor p.params with
  | .ok vals => .ok vals false false
  | .error e => .err e

def execLegacyAggregateRef (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) :
    W12AggOutcome :=
  if p.elideEmpty && p.isKnownEmpty then
    .ok p.emptyDefaults true false
  else if canUseFusedAgg env then
    match unwrapAggParams p.params env.vendor env.pgGuardNaiveDt with
    | none => execAggViaCursor o p
    | some ws =>
      match o.execWire ws with
      | .ok vals => .ok vals false true
      | .error _ => execAggViaCursor o p
  else
    execAggViaCursor o p

def tryExecPlanAggregate (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) :
    Option W12AggOutcome :=
  if p.elideEmpty && p.isKnownEmpty then
    some (.ok p.emptyDefaults true false)
  else if !canUseFusedAgg env then
    none
  else
    match unwrapAggParams p.params env.vendor env.pgGuardNaiveDt with
    | none => none
    | some ws =>
      match o.execWire ws with
      | .ok vals => some (.ok vals false true)
      | .error _ => none

def execPlanAggregateFused (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) :
    W12AggOutcome :=
  match tryExecPlanAggregate env o p with
  | some outcome => outcome
  | none => execLegacyAggregateRef env o p

/-! ### 4. Direct-Plan Routing Soundness (`is_debug_or_logged`, Upserts, Count, Refresh) -/

structure W12DebugEnv where
  forceDebugCursor : Bool
  settingsWrapped : Bool
  settingsDebug : Bool
  isBaseQueriesLoggedProp : Bool
  connQueriesLogged : Bool
  deriving DecidableEq, Repr

def isDebugOrLoggedRef (e : W12DebugEnv) : Bool :=
  e.forceDebugCursor || e.connQueriesLogged

def isDebugOrLoggedFast (e : W12DebugEnv) : Bool :=
  if e.forceDebugCursor then true
  else if e.settingsWrapped && e.isBaseQueriesLoggedProp then e.settingsDebug
  else e.connQueriesLogged

inductive W12ExecTarget where
  | shortCircuitEmpty
  | planGetPk
  | planModels
  | planValuesListHydrate
  | planCount
  | planGetPkRows
  | legacyFallback
  deriving DecidableEq, Repr

structure W12UpsertLookupReq where
  directDriverEnabled : Bool
  isUnified : Bool
  isDebugOrLogged : Bool
  hasExecuteWrappers : Bool
  isSinglePk : Bool
  hasForUpdate : Bool
  canNativeHydrate : Bool
  hasCustomConverters : Bool
  planKnownEmpty : Bool
  deriving DecidableEq, Repr

def routeUpsertLookup (r : W12UpsertLookupReq) : W12ExecTarget :=
  if r.planKnownEmpty then
    .shortCircuitEmpty
  else if !r.directDriverEnabled || !r.isUnified || r.isDebugOrLogged || r.hasExecuteWrappers then
    .legacyFallback
  else if r.isSinglePk && !r.hasForUpdate then
    .planGetPk
  else if r.canNativeHydrate && !r.hasCustomConverters then
    .planModels
  else
    .planValuesListHydrate

def routeCount (directEnabled isUnified isDebug hasWrappers isKnownEmpty : Bool) : W12ExecTarget :=
  if isKnownEmpty then
    .shortCircuitEmpty
  else if directEnabled && isUnified && !isDebug && !hasWrappers then
    .planCount
  else
    .legacyFallback

def routeRefreshRows (directEnabled isUnified isDebug hasWrappers : Bool) : W12ExecTarget :=
  if directEnabled && isUnified && !isDebug && !hasWrappers then
    .planGetPkRows
  else
    .legacyFallback

end Stochelo
