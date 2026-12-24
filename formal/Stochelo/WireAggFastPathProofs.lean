import Stochelo.WireAggFastPath

namespace Stochelo

/-!
# Wire Aggregate Fast-Path Machine-Checked Proofs (`WireAggFastPathProofs.lean`)

24 machine-checked theorems covering timezone cache and fused aggregate wire invariants (complete proofs,
standard axioms only):
1.  `tzKeyFast_equiv_ref`
2.  `tzKeyFast_sqlite_utc_singleton`
3.  `tzKeyFast_pg_utc_singleton`
4.  `tzKeyFast_active_override_disables_utc_coercion`
5.  `tzKeyFast_pg_non_utc_session_disables_coercion`
6.  `tzKeyFast_naive_sqlite_always_naive`
7.  `pgTzStep_preserves_synced`
8.  `resolveColsHoisted_equiv_perCol`
9.  `resolveColsHoisted_preserves_length`
10. `coercionCache_lookup_sound`
11. `coercionCache_insert_preserves_consistency_and_bound`
12. `coercionCache_tz_key_change_misses_stale`
13. `execPlanAggregateFused_equiv_legacyRef`
14. `execPlanAggregateFused_elide_empty_returns_defaults_no_db`
15. `execPlanAggregateFused_no_elide_queries_db`
16. `execPlanAggregateFused_nonstd_deferred_falls_back`
17. `unwrapAggParams_sound_on_prim_and_std`
18. `execPlanAggregateFused_error_parity`
19. `isDebugOrLoggedFast_equiv_ref`
20. `routeUpsertLookup_for_update_never_uses_get_pk`
21. `routeUpsertLookup_debug_or_wrappers_always_fallback`
22. `routeUpsertLookup_custom_converters_uses_values_list_hydration`
23. `routeCount_empty_short_circuits`
24. `routeRefreshRows_unified_clean_uses_get_pk_rows`
-/

/-! ### Part 1: Timezone Cache Key and PostgreSQL Session Timezone Soundness -/

-- Theorem 1: Under well-formed session/connection invariants, the fast UTC singleton
-- `_wire_tz_cache_key` returns the exact same key as the canonical reference key.
theorem tzKeyFast_equiv_ref (env : W12TzEnv) (hWf : env.WellFormed) :
    tzKeyFast env = tzKeyRef env := by
  rcases hWf with ⟨hSync, hConnUtc, hConnNoTz⟩
  unfold tzKeyFast tzKeyRef
  cases hUse : env.useTz with
  | false =>
    simp only [Bool.not_false, ↓reduceIte]
    cases hV : env.vendor with
    | sqlite => rfl
    | other => rfl
    | postgres =>
      cases hUni : env.isUnifiedPg with
      | false => simp
      | true =>
        simp only [↓reduceIte, hSync]
        by_cases hPgUtc : (env.pgSessionTz == "UTC") = true
        · have hPgEq : env.pgSessionTz = "UTC" := eq_of_beq hPgUtc
          simp only [hPgUtc, Bool.true_and, ↓reduceIte]
          by_cases hDef : (env.defaultTz == "UTC") = true
          · by_cases hNone : env.connSettingsTzNone = true
            · have hConn : env.connTz = "UTC" := hConnNoTz hUse hNone (eq_of_beq hDef)
              simp [hDef, hNone, hConn]
            · simp [hDef, hNone, hPgEq]
          · simp [hDef, hPgEq]
        · have hPgFalse : (env.pgSessionTz == "UTC") = false := by
            cases hB : (env.pgSessionTz == "UTC")
            · rfl
            · exact absurd hB hPgUtc
          simp [hPgFalse]
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
    cases hOvr : env.activeOverride with
    | some tz =>
      simp only [Option.isNone_some, Bool.false_and, Bool.false_eq_true, ↓reduceIte, hSync]
      cases hV : env.vendor with
      | sqlite => rfl
      | other => rfl
      | postgres =>
        cases hUni : env.isUnifiedPg with
        | false => simp
        | true =>
          by_cases hPg : env.pgSessionTz = "UTC" <;> simp [hPg]
    | none =>
      simp only [Option.isNone_none, Bool.true_and, W12TzEnv.effectiveCurTz, hOvr, hSync]
      by_cases hDef : (env.defaultTz == "UTC") = true
      · have hDefEq : env.defaultTz = "UTC" := eq_of_beq hDef
        by_cases hFastConn : (env.connTz == "UTC" || env.connSettingsTzNone) = true
        · have hConnEq : env.connTz = "UTC" := by
            rcases Bool.or_eq_true_iff.mp hFastConn with hC | hN
            · exact eq_of_beq hC
            · exact hConnUtc hUse hN
          simp only [hDefEq, hConnEq, beq_self_eq_true, Bool.true_or, Bool.and_self, ↓reduceIte]
          cases hV : env.vendor with
          | sqlite => simp
          | other => simp
          | postgres =>
            cases hUni : env.isUnifiedPg with
            | false => simp
            | true =>
              by_cases hPg : env.pgSessionTz = "UTC" <;> simp [hPg]
        · have hFastFalse : (env.connTz == "UTC" || env.connSettingsTzNone) = false := by
            cases hB : (env.connTz == "UTC" || env.connSettingsTzNone)
            · rfl
            · exact absurd hB hFastConn
          simp only [hDef, hFastFalse, Bool.and_false, Bool.false_eq_true, ↓reduceIte]
          cases hV : env.vendor with
          | sqlite => rfl
          | other => rfl
          | postgres =>
            cases hUni : env.isUnifiedPg with
            | false => simp
            | true =>
              by_cases hPg : env.pgSessionTz = "UTC" <;> simp [hPg]
      · have hDefFalse : (env.defaultTz == "UTC") = false := by
          cases hB : (env.defaultTz == "UTC")
          · rfl
          · exact absurd hB hDef
        simp only [hDefFalse, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
        cases hV : env.vendor with
        | sqlite => rfl
        | other => rfl
        | postgres =>
          cases hUni : env.isUnifiedPg with
          | false => simp
          | true =>
            by_cases hPg : env.pgSessionTz = "UTC" <;> simp [hPg]

-- Theorem 2: Standard SQLite UTC settings hit the pre-allocated `.sqliteUtc` singleton
-- and select `COERCE_DATETIME_UTC`.
theorem tzKeyFast_sqlite_utc_singleton
    (env : W12TzEnv)
    (hV : env.vendor = .sqlite)
    (hUse : env.useTz = true)
    (hOvr : env.activeOverride = none)
    (hDef : env.defaultTz = "UTC")
    (hConn : env.connTz = "UTC") :
    tzKeyFast env = .sqliteUtc ∧ datetimeCoercion (tzKeyFast env) = some .utc := by
  have hk : tzKeyFast env = .sqliteUtc := by
    simp [tzKeyFast, hV, hUse, hOvr, hDef, hConn]
  exact ⟨hk, by simp [hk, datetimeCoercion]⟩

-- Theorem 3: Standard unified PostgreSQL UTC settings hit `.pgUtc` and select `COERCE_DATETIME_UTC`.
theorem tzKeyFast_pg_utc_singleton
    (env : W12TzEnv)
    (hV : env.vendor = .postgres)
    (hUse : env.useTz = true)
    (hOvr : env.activeOverride = none)
    (hDef : env.defaultTz = "UTC")
    (hConn : env.connTz = "UTC")
    (hUtc : env.pgSessionTzIsUtc = true) :
    tzKeyFast env = .pgUtc ∧ datetimeCoercion (tzKeyFast env) = some .utc := by
  have hk : tzKeyFast env = .pgUtc := by
    simp [tzKeyFast, hV, hUse, hOvr, hDef, hConn, hUtc]
  exact ⟨hk, by simp [hk, datetimeCoercion]⟩

-- Theorem 4: An active non-UTC `timezone.override` disables direct UTC datetime coercion.
theorem tzKeyFast_active_override_disables_utc_coercion
    (env : W12TzEnv) (tz : String)
    (hUse : env.useTz = true)
    (hOvr : env.activeOverride = some tz)
    (hNe : tz ≠ "UTC") :
    datetimeCoercion (tzKeyFast env) = none := by
  have hBeq : (tz == "UTC") = false := beq_false_of_ne hNe
  unfold tzKeyFast
  simp only [hUse, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hOvr, Option.isNone_some,
    Bool.false_and, W12TzEnv.effectiveCurTz]
  cases env.vendor with
  | sqlite =>
    simp [hBeq, datetimeCoercion]
  | postgres =>
    cases (env.isUnifiedPg && !env.pgSessionTzIsUtc) with
    | true => simp [datetimeCoercion]
    | false => simp [hBeq, datetimeCoercion]
  | other =>
    simp [hBeq, datetimeCoercion]

-- Theorem 5: On a unified PostgreSQL session with non-UTC live `TimeZone`, direct datetime
-- coercion is disabled for both `USE_TZ = true` and `USE_TZ = false`.
theorem tzKeyFast_pg_non_utc_session_disables_coercion
    (env : W12TzEnv)
    (hV : env.vendor = .postgres)
    (hUni : env.isUnifiedPg = true)
    (hNotUtc : env.pgSessionTzIsUtc = false) :
    datetimeCoercion (tzKeyFast env) = none := by
  unfold tzKeyFast
  cases hUse : env.useTz with
  | false =>
    simp [hV, hUni, hNotUtc, datetimeCoercion]
  | true =>
    simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte, hV, hUni, hNotUtc,
      Bool.not_false, Bool.and_self]
    split <;> simp [datetimeCoercion]

-- Theorem 6: SQLite with `USE_TZ = false` always returns `.sqliteNoTz` and `COERCE_DATETIME_NAIVE`.
theorem tzKeyFast_naive_sqlite_always_naive
    (env : W12TzEnv)
    (hV : env.vendor = .sqlite)
    (hUse : env.useTz = false) :
    tzKeyFast env = .sqliteNoTz ∧ datetimeCoercion (tzKeyFast env) = some .naive := by
  have hk : tzKeyFast env = .sqliteNoTz := by
    simp [tzKeyFast, hV, hUse]
  exact ⟨hk, by simp [hk, datetimeCoercion]⟩

-- Theorem 7: Every PostgreSQL session statement (`set_config`, `SET [LOCAL] TIME ZONE`,
-- `RESET TIME ZONE`, `BEGIN`, `COMMIT`, `ROLLBACK`) preserves `tz_is_utc` synchronization.
theorem pgTzStep_preserves_synced (s : PgTzState) (stmt : PgTzStmt) (hSync : s.Synced) :
    (pgTzStep s stmt).Synced := by
  unfold PgTzState.Synced pgTzStep
  cases stmt with
  | setConfigTz newTz isLocal => simp
  | setTz newTz => simp
  | setLocalTz newTz =>
    cases s.inTx with
    | true => simp
    | false => exact hSync
  | resetTz => simp
  | otherQuery => exact hSync
  | beginTx =>
    cases s.inTx with
    | true => exact hSync
    | false => exact hSync
  | commitTx =>
    cases s.inTx with
    | true => simp
    | false => exact hSync
  | rollbackTx =>
    cases s.inTx with
    | true => simp
    | false => exact hSync

/-! ### Part 2: Per-Query `tz_key` Hoisting and Bounded Item Coercion Cache -/

-- Theorem 8: Hoisting `tzKeyFast env` once per query yields the exact same coercion vector
-- as recomputing `tzKeyFast env` for every column.
theorem resolveColsHoisted_equiv_perCol (env : W12TzEnv) (cols : List W12ColSpec) :
    resolveColsHoisted env cols = resolveColsPerCol env cols := by
  unfold resolveColsHoisted
  induction cols with
  | nil => rfl
  | cons c rest ih =>
    simp only [resolveColsWithKey, resolveColsPerCol]
    rw [ih]

-- Theorem 9: When column coercion resolution succeeds, the output length matches column count.
theorem resolveColsHoisted_preserves_length
    (env : W12TzEnv) (cols : List W12ColSpec) (codes : List W12CoerceCode)
    (hOk : resolveColsHoisted env cols = some codes) :
    codes.length = cols.length := by
  unfold resolveColsHoisted at hOk
  induction cols generalizing codes with
  | nil =>
    simp [resolveColsWithKey] at hOk
    subst hOk; rfl
  | cons c rest ih =>
    simp only [resolveColsWithKey] at hOk
    cases h1 : resolveSingleCol (tzKeyFast env) c with
    | none => simp [h1] at hOk
    | some code =>
      cases h2 : resolveColsWithKey (tzKeyFast env) rest with
      | none => simp [h1, h2] at hOk
      | some restCodes =>
        simp [h1, h2] at hOk
        subst hOk
        simp [ih restCodes h2]

-- Theorem 10: Any hit in a consistent coercion cache returns the exact uncached resolution.
theorem coercionCache_lookup_sound
    (cache : W12CoercionCache) (key : W12ItemsCacheKey)
    (val : Option (List W12CoerceCode))
    (hCons : cache.Consistent)
    (hHit : cache.lookup key = some val) :
    val = resolveColsWithKey key.tzKey key.itemsSig := by
  unfold W12CoercionCache.lookup at hHit
  cases hFind : cache.entries.find? (fun p => p.1 == key) with
  | none => simp [hFind] at hHit
  | some pair =>
    simp [hFind] at hHit
    have hMem : pair ∈ cache.entries := List.mem_of_find?_eq_some hFind
    have hPred := List.find?_some hFind
    have hKeyEq : pair.1 = key := eq_of_beq hPred
    have hEq := hCons pair.1 pair.2 hMem
    rw [← hHit, hEq, hKeyEq]

-- Theorem 11: Inserting a freshly computed coercion vector into a bounded consistent cache
-- preserves consistency and enforces the capacity bound `entries.length ≤ maxCap`.
theorem coercionCache_insert_preserves_consistency_and_bound
    (cache : W12CoercionCache) (key : W12ItemsCacheKey)
    (hCons : cache.Consistent)
    (hCap : cache.maxCap > 0) :
    let val := resolveColsWithKey key.tzKey key.itemsSig
    let cache' := cache.insert key val
    cache'.Consistent ∧ cache'.entries.length ≤ cache'.maxCap := by
  intro val cache'
  constructor
  · intro k v hMem
    simp only [cache', W12CoercionCache.insert] at hMem
    rcases List.mem_cons.mp hMem with hHead | hTail
    · rcases Prod.mk.inj hHead with ⟨rfl, rfl⟩
      rfl
    · split at hTail
      · cases hTail
      · exact hCons k v hTail
  · simp only [cache', W12CoercionCache.insert]
    split <;> simp <;> omega

-- Theorem 12: Entries stored under a different `tz_key` cannot match a query with a new `tz_key`.
theorem coercionCache_tz_key_change_misses_stale
    (cache : W12CoercionCache) (kNew : W12ItemsCacheKey)
    (hStale : ∀ p ∈ cache.entries, p.1.tzKey ≠ kNew.tzKey) :
    cache.lookup kNew = none := by
  unfold W12CoercionCache.lookup
  have hNone : cache.entries.find? (fun p => p.1 == kNew) = none := by
    rw [List.find?_eq_none]
    intro p hp hEq
    have hKeyEq : p.1 = kNew := eq_of_beq hEq
    exact hStale p hp (by rw [hKeyEq])
  simp [hNone]

/-! ### Part 3: Fused `exec_plan_aggregate` Refinement and `DeferredDbPrep` Unwrap -/

-- Theorem 13: Fused `exec_plan_aggregate` produces the exact same outcome as legacy
-- `compile_aggregate_items` + `exec_aggregate` + cursor fallback across all environments.
theorem execPlanAggregateFused_equiv_legacyRef
    (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) :
    execPlanAggregateFused env o p = execLegacyAggregateRef env o p := by
  unfold execPlanAggregateFused tryExecPlanAggregate execLegacyAggregateRef
  cases hElide : (p.elideEmpty && p.isKnownEmpty) with
  | true => simp
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    cases hRoute : canUseFusedAgg env with
    | false => simp
    | true =>
      simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
      cases hParams : unwrapAggParams p.params env.vendor env.pgGuardNaiveDt with
      | none => simp
      | some ws =>
        cases hExec : o.execWire ws with
        | ok vals => simp [hExec]
        | error e => simp [hExec]

-- Theorem 14: When `elide_empty` is true and the plan is known empty, fused aggregate
-- short-circuits directly to `emptyDefaults` without DB execution or wire telemetry.
theorem execPlanAggregateFused_elide_empty_returns_defaults_no_db
    (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan)
    (hElide : p.elideEmpty = true)
    (hEmpty : p.isKnownEmpty = true) :
    execPlanAggregateFused env o p = .ok p.emptyDefaults true false := by
  rw [execPlanAggregateFused_equiv_legacyRef]
  simp [execLegacyAggregateRef, hElide, hEmpty]

-- Theorem 15: When `elide_empty` is false (e.g., `Coalesce(Sum(...), Value(0))`),
-- a known-empty plan still executes against the DB rather than returning raw empty defaults.
theorem execPlanAggregateFused_no_elide_queries_db
    (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) (ws : List Int)
    (vals : List (Option Int))
    (hNoElide : p.elideEmpty = false)
    (hRoute : canUseFusedAgg env = true)
    (hParams : unwrapAggParams p.params env.vendor env.pgGuardNaiveDt = some ws)
    (hWire : o.execWire ws = .ok vals) :
    execPlanAggregateFused env o p = .ok vals false true := by
  rw [execPlanAggregateFused_equiv_legacyRef]
  simp [execLegacyAggregateRef, hNoElide, hRoute, hParams, hWire]

-- Theorem 16: Any non-standard `DeferredDbPrep` parameter causes `tryExecPlanAggregate`
-- to decline cleanly (`none`) and fall back to cursor execution.
theorem execPlanAggregateFused_nonstd_deferred_falls_back
    (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan)
    (hNotElided : (p.elideEmpty && p.isKnownEmpty) = false)
    (hHasNonStd : W12AggParam.deferredNonStd ∈ p.params) :
    tryExecPlanAggregate env o p = none ∧ execPlanAggregateFused env o p = execAggViaCursor o p := by
  have hUnwrapNone : ∀ ps : List W12AggParam,
      W12AggParam.deferredNonStd ∈ ps →
      unwrapAggParams ps env.vendor env.pgGuardNaiveDt = none := by
    intro ps hIn
    induction ps with
    | nil => cases hIn
    | cons x rest ih =>
      rcases List.mem_cons.mp hIn with rfl | hTail
      · simp [unwrapAggParams, unwrapAggParam]
      · simp only [unwrapAggParams, ih hTail]
        cases unwrapAggParam x env.vendor env.pgGuardNaiveDt <;> rfl
  have hNone := hUnwrapNone p.params hHasNonStd
  constructor
  · unfold tryExecPlanAggregate
    cases canUseFusedAgg env <;> simp [hNotElided, hNone]
  · rw [execPlanAggregateFused_equiv_legacyRef]
    unfold execLegacyAggregateRef
    cases canUseFusedAgg env <;> simp [hNotElided, hNone]

-- Theorem 17: Primitive and standard-field `DeferredDbPrep` parameters unwrap cleanly in Rust
-- without Python fallback and preserve parameter arity.
theorem unwrapAggParams_sound_on_prim_and_std
    (ps : List W12AggParam) (vendor : W12Vendor) (pgGuardNaiveDt : Bool)
    (hDirect : ps.all W12AggParam.isRustDirect = true) :
    ∃ ws, unwrapAggParams ps vendor pgGuardNaiveDt = some ws ∧ ws.length = ps.length := by
  induction ps with
  | nil => exact ⟨[], rfl, rfl⟩
  | cons p rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hDirect
    rcases hDirect with ⟨hP, hRest⟩
    rcases ih hRest with ⟨ws, hWs, hLen⟩
    cases p with
    | prim v => exact ⟨v :: ws, by simp [unwrapAggParams, unwrapAggParam, hWs], by simp [hLen]⟩
    | deferredStd v =>
      exact ⟨v :: ws, by simp [unwrapAggParams, unwrapAggParam, hWs], by simp [hLen]⟩
    | deferredNonStd => simp [W12AggParam.isRustDirect] at hP
    | naiveDt _ => simp [W12AggParam.isRustDirect] at hP

-- Theorem 18: When the database raises an error on a non-elided aggregate, fused and legacy
-- paths surface the exact same error.
theorem execPlanAggregateFused_error_parity
    (env : W12AggRouteEnv) (o : W12AggOracle) (p : W12AggPlan) (e : String)
    (hNotElided : (p.elideEmpty && p.isKnownEmpty) = false)
    (hCons : o.Consistent env)
    (hErr : o.execCursor p.params = .error e) :
    execPlanAggregateFused env o p = .err e ∧ execLegacyAggregateRef env o p = .err e := by
  have hRef : execLegacyAggregateRef env o p = .err e := by
    unfold execLegacyAggregateRef execAggViaCursor
    simp only [hNotElided, Bool.false_eq_true, ↓reduceIte]
    cases canUseFusedAgg env with
    | false => simp [hErr]
    | true =>
      cases hConv : unwrapAggParams p.params env.vendor env.pgGuardNaiveDt with
      | none => simp [hErr]
      | some ws =>
        have hWire := hCons p.params ws hConv
        rw [hErr] at hWire
        simp [hWire, hErr]
  exact ⟨by rw [execPlanAggregateFused_equiv_legacyRef]; exact hRef, hRef⟩

/-! ### Part 4: Direct-Plan Routing Soundness -/

-- Theorem 19: Fast `is_debug_or_logged` matches canonical `conn.force_debug_cursor || conn.queries_logged`
-- whenever Django's base `queries_logged` property is unmodified.
theorem isDebugOrLoggedFast_equiv_ref
    (e : W12DebugEnv)
    (hBase : e.settingsWrapped = true → e.isBaseQueriesLoggedProp = true →
      e.connQueriesLogged = (e.forceDebugCursor || e.settingsDebug)) :
    isDebugOrLoggedFast e = isDebugOrLoggedRef e := by
  unfold isDebugOrLoggedFast isDebugOrLoggedRef
  cases hF : e.forceDebugCursor with
  | true => simp
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte, Bool.false_or]
    cases hW : e.settingsWrapped with
    | false => simp
    | true =>
      cases hP : e.isBaseQueriesLoggedProp with
      | false => simp
      | true =>
        have hEq := hBase hW hP
        simp [hF] at hEq
        simp [hEq]

-- Theorem 20: Upsert lookup with `SELECT ... FOR UPDATE` never routes to `exec_plan_get_pk`.
theorem routeUpsertLookup_for_update_never_uses_get_pk
    (r : W12UpsertLookupReq) (hFu : r.hasForUpdate = true) :
    routeUpsertLookup r ≠ .planGetPk := by
  unfold routeUpsertLookup
  cases r.planKnownEmpty <;>
    cases r.directDriverEnabled <;>
    cases r.isUnified <;>
    cases r.isDebugOrLogged <;>
    cases r.hasExecuteWrappers <;>
    cases r.isSinglePk <;>
    cases r.canNativeHydrate <;>
    cases r.hasCustomConverters <;>
    simp [hFu]

-- Theorem 21: Debug cursor logging or active `execute_wrappers` forces non-empty upsert lookup
-- to decline direct plan execution.
theorem routeUpsertLookup_debug_or_wrappers_always_fallback
    (r : W12UpsertLookupReq)
    (hNonEmpty : r.planKnownEmpty = false)
    (hGuard : r.isDebugOrLogged = true ∨ r.hasExecuteWrappers = true) :
    routeUpsertLookup r = .legacyFallback := by
  unfold routeUpsertLookup
  rcases hGuard with hD | hW
  · simp [hNonEmpty, hD]
  · simp [hNonEmpty, hW]

-- Theorem 22: Non-PK unified upsert lookups with custom converters or non-native hydration
-- route to `planValuesListHydrate` rather than native `exec_plan_models`.
theorem routeUpsertLookup_custom_converters_uses_values_list_hydration
    (r : W12UpsertLookupReq)
    (hNonEmpty : r.planKnownEmpty = false)
    (hDirect : r.directDriverEnabled = true)
    (hUni : r.isUnified = true)
    (hNoDebug : r.isDebugOrLogged = false)
    (hNoWrap : r.hasExecuteWrappers = false)
    (hNotGetPk : r.isSinglePk = false ∨ r.hasForUpdate = true)
    (hNeedsPy : r.hasCustomConverters = true ∨ r.canNativeHydrate = false) :
    routeUpsertLookup r = .planValuesListHydrate := by
  unfold routeUpsertLookup
  have hCond1 : (r.isSinglePk && !r.hasForUpdate) = false := by
    rcases hNotGetPk with hS | hF
    · simp [hS]
    · simp [hF]
  have hCond2 : (r.canNativeHydrate && !r.hasCustomConverters) = false := by
    rcases hNeedsPy with hC | hN
    · simp [hC]
    · simp [hN]
  simp [hNonEmpty, hDirect, hUni, hNoDebug, hNoWrap, hCond1, hCond2]

-- Theorem 23: Known-empty (`AlwaysFalse`) plans short-circuit `count()` regardless of backend flags.
theorem routeCount_empty_short_circuits
    (directEnabled isUnified isDebug hasWrappers : Bool) :
    routeCount directEnabled isUnified isDebug hasWrappers true = .shortCircuitEmpty := by
  simp [routeCount]

-- Theorem 24: `refresh_from_db()` routes to `exec_plan_get_pk_rows` iff direct driver and unified
-- session are active without debug logging or execute wrappers.
theorem routeRefreshRows_unified_clean_uses_get_pk_rows
    (directEnabled isUnified isDebug hasWrappers : Bool) :
    routeRefreshRows directEnabled isUnified isDebug hasWrappers = .planGetPkRows ↔
      directEnabled = true ∧ isUnified = true ∧ isDebug = false ∧ hasWrappers = false := by
  unfold routeRefreshRows
  cases directEnabled <;> cases isUnified <;> cases isDebug <;> cases hasWrappers <;> simp

#print axioms tzKeyFast_equiv_ref
#print axioms tzKeyFast_sqlite_utc_singleton
#print axioms tzKeyFast_pg_utc_singleton
#print axioms tzKeyFast_active_override_disables_utc_coercion
#print axioms tzKeyFast_pg_non_utc_session_disables_coercion
#print axioms tzKeyFast_naive_sqlite_always_naive
#print axioms pgTzStep_preserves_synced
#print axioms resolveColsHoisted_equiv_perCol
#print axioms resolveColsHoisted_preserves_length
#print axioms coercionCache_lookup_sound
#print axioms coercionCache_insert_preserves_consistency_and_bound
#print axioms coercionCache_tz_key_change_misses_stale
#print axioms execPlanAggregateFused_equiv_legacyRef
#print axioms execPlanAggregateFused_elide_empty_returns_defaults_no_db
#print axioms execPlanAggregateFused_no_elide_queries_db
#print axioms execPlanAggregateFused_nonstd_deferred_falls_back
#print axioms unwrapAggParams_sound_on_prim_and_std
#print axioms execPlanAggregateFused_error_parity
#print axioms isDebugOrLoggedFast_equiv_ref
#print axioms routeUpsertLookup_for_update_never_uses_get_pk
#print axioms routeUpsertLookup_debug_or_wrappers_always_fallback
#print axioms routeUpsertLookup_custom_converters_uses_values_list_hydration
#print axioms routeCount_empty_short_circuits
#print axioms routeRefreshRows_unified_clean_uses_get_pk_rows

end Stochelo
