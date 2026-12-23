import Stochelo.Wave17ExecuteWrappers

namespace Stochelo.Wave17ExecuteWrappers

/-!
# Wave 17 Machine-Checked Proofs (`Wave17ExecuteWrappersProofs.lean`)

15 machine-checked theorems covering Wave 17 Branch 1 (`connection.execute_wrappers`
native support on the direct Rust wire fast path, standard axioms only):
1.  `empty_wrappers_equals_direct_wire`
2.  `djangoCompose_nil`
3.  `djangoCompose_cons`
4.  `two_wrappers_lifo_order`
5.  `pure_observer_preserves_sql_params_outcome`
6.  `pure_observer_chain_preserves_sql_params_outcome`
7.  `sql_mutator_propagates_to_rust_wire`
8.  `sqlcommenter_append_reaches_rust_wire`
9.  `sqlcommenter_prepend_reaches_rust_wire`
10. `param_mutator_propagates_to_rust_wire`
11. `blocker_raise_prevents_db_exec_and_propagates_error`
12. `outer_observer_around_blocker_never_executes_db`
13. `short_circuit_prevents_db_exec_and_double_run`
14. `active_wrappers_bypass_fused_plan_keep_direct_wire`
15. `debug_cursor_always_defers_for_capture_queries`
-/

/-! ### Part 1: Empty Wrappers & LIFO Composition Order -/

theorem empty_wrappers_equals_direct_wire
    (rowCount : String → List String → Nat) (req : QueryReq) :
    runWithExecuteWrappers [] rowCount req = rustBaseExecutor rowCount req := by
  rfl

theorem djangoCompose_nil (base : QueryReq → ExecState) :
    djangoCompose [] base = base := by
  rfl

theorem djangoCompose_cons (w : WrapperAction) (ws : List WrapperAction)
    (base : QueryReq → ExecState) :
    djangoCompose (w :: ws) base = applyWrapper w (djangoCompose ws base) := by
  unfold djangoCompose
  rw [List.reverse_cons, List.foldl_append]
  rfl

theorem two_wrappers_lifo_order
    (outerTag innerTag : String)
    (rowCount : String → List String → Nat)
    (req : QueryReq)
    (hSingle : req.many = false) :
    (runWithExecuteWrappers [.observe outerTag, .observe innerTag] rowCount req).trace =
      ["enter:" ++ outerTag, "enter:" ++ innerTag, "db:wire",
       "exit:" ++ innerTag, "exit:" ++ outerTag] := by
  simp [runWithExecuteWrappers, djangoCompose_cons, djangoCompose_nil,
    applyWrapper, rustBaseExecutor, hSingle]

/-! ### Part 2: Pure Observer Preservation -/

theorem pure_observer_preserves_sql_params_outcome
    (tag : String)
    (next : QueryReq → ExecState)
    (req : QueryReq) :
    let res := applyWrapper (.observe tag) next req
    let base := next req
    res.dbExecCount = base.dbExecCount
      ∧ res.executedSql = base.executedSql
      ∧ res.executedParams = base.executedParams
      ∧ res.outcome = base.outcome := by
  simp [applyWrapper]

private theorem pure_observer_chain_djangoCompose
    (wrappers : List WrapperAction)
    (hAllObs : ∀ w ∈ wrappers, isPureObserver w = true)
    (base : QueryReq → ExecState)
    (req : QueryReq) :
    let res := djangoCompose wrappers base req
    let b := base req
    res.dbExecCount = b.dbExecCount
      ∧ res.executedSql = b.executedSql
      ∧ res.executedParams = b.executedParams
      ∧ res.outcome = b.outcome := by
  induction wrappers with
  | nil =>
    simp [djangoCompose_nil]
  | cons w ws ih =>
    have hw : isPureObserver w = true := hAllObs w (by simp)
    have hws : ∀ u ∈ ws, isPureObserver u = true := fun u hu => hAllObs u (by simp [hu])
    cases w with
    | observe tag =>
      dsimp only
      rw [djangoCompose_cons]
      have hStep := pure_observer_preserves_sql_params_outcome tag (djangoCompose ws base) req
      have hRest := ih hws
      exact ⟨hStep.1.trans hRest.1, hStep.2.1.trans hRest.2.1,
             hStep.2.2.1.trans hRest.2.2.1, hStep.2.2.2.trans hRest.2.2.2⟩
    | mutateSql _ _ => simp [isPureObserver] at hw
    | mutateParams _ _ => simp [isPureObserver] at hw
    | blockRaise _ _ => simp [isPureObserver] at hw
    | shortCircuit _ => simp [isPureObserver] at hw

theorem pure_observer_chain_preserves_sql_params_outcome
    (wrappers : List WrapperAction)
    (hAllObs : ∀ w ∈ wrappers, isPureObserver w = true)
    (rowCount : String → List String → Nat)
    (req : QueryReq) :
    let res := runWithExecuteWrappers wrappers rowCount req
    let base := rustBaseExecutor rowCount req
    res.dbExecCount = base.dbExecCount
      ∧ res.executedSql = base.executedSql
      ∧ res.executedParams = base.executedParams
      ∧ res.outcome = base.outcome := by
  cases wrappers with
  | nil =>
    simp [runWithExecuteWrappers]
  | cons w ws =>
    simpa [runWithExecuteWrappers] using
      pure_observer_chain_djangoCompose (w :: ws) hAllObs (rustBaseExecutor rowCount) req

/-! ### Part 3: SQL & Parameter Mutations Propagate to Direct Rust Wire -/

theorem sql_mutator_propagates_to_rust_wire
    (tag : String)
    (f : String → String)
    (rowCount : String → List String → Nat)
    (req : QueryReq)
    (hSingle : req.many = false) :
    let res := runWithExecuteWrappers [.mutateSql tag f] rowCount req
    res.dbExecCount = 1
      ∧ res.executedSql = some (f req.sql)
      ∧ res.executedParams = some req.params
      ∧ res.outcome = .wireOk (f req.sql) req.params (rowCount (f req.sql) req.params) := by
  simp [runWithExecuteWrappers, djangoCompose_cons, djangoCompose_nil,
    applyWrapper, rustBaseExecutor, hSingle]

theorem sqlcommenter_append_reaches_rust_wire
    (tag comment : String)
    (rowCount : String → List String → Nat)
    (req : QueryReq)
    (hSingle : req.many = false) :
    let res := runWithExecuteWrappers [.mutateSql tag (appendSqlComment comment)] rowCount req
    res.executedSql = some (req.sql ++ " /* " ++ comment ++ " */")
      ∧ res.outcome =
        .wireOk (req.sql ++ " /* " ++ comment ++ " */") req.params
          (rowCount (req.sql ++ " /* " ++ comment ++ " */") req.params) := by
  simp [runWithExecuteWrappers, djangoCompose_cons, djangoCompose_nil,
    applyWrapper, rustBaseExecutor, appendSqlComment, hSingle]

theorem sqlcommenter_prepend_reaches_rust_wire
    (tag comment : String)
    (rowCount : String → List String → Nat)
    (req : QueryReq)
    (hSingle : req.many = false) :
    let res := runWithExecuteWrappers [.mutateSql tag (prependSqlComment comment)] rowCount req
    res.executedSql = some ("/* " ++ comment ++ " */ " ++ req.sql)
      ∧ res.outcome =
        .wireOk ("/* " ++ comment ++ " */ " ++ req.sql) req.params
          (rowCount ("/* " ++ comment ++ " */ " ++ req.sql) req.params) := by
  simp [runWithExecuteWrappers, djangoCompose_cons, djangoCompose_nil,
    applyWrapper, rustBaseExecutor, prependSqlComment, hSingle]

theorem param_mutator_propagates_to_rust_wire
    (tag : String)
    (g : List String → List String)
    (rowCount : String → List String → Nat)
    (req : QueryReq)
    (hSingle : req.many = false) :
    let res := runWithExecuteWrappers [.mutateParams tag g] rowCount req
    res.dbExecCount = 1
      ∧ res.executedSql = some req.sql
      ∧ res.executedParams = some (g req.params)
      ∧ res.outcome = .wireOk req.sql (g req.params) (rowCount req.sql (g req.params)) := by
  simp [runWithExecuteWrappers, djangoCompose_cons, djangoCompose_nil,
    applyWrapper, rustBaseExecutor, hSingle]

/-! ### Part 4: Blocking, Aborting, and Short-Circuiting Wrappers -/

theorem blocker_raise_prevents_db_exec_and_propagates_error
    (tag err : String)
    (innerWrappers : List WrapperAction)
    (rowCount : String → List String → Nat)
    (req : QueryReq) :
    let res := runWithExecuteWrappers (.blockRaise tag err :: innerWrappers) rowCount req
    res.dbExecCount = 0
      ∧ res.executedSql = none
      ∧ res.executedParams = none
      ∧ res.outcome = .raised err := by
  simp [runWithExecuteWrappers, djangoCompose_cons, applyWrapper]

theorem outer_observer_around_blocker_never_executes_db
    (outerTag blockTag err : String)
    (innerWrappers : List WrapperAction)
    (rowCount : String → List String → Nat)
    (req : QueryReq) :
    let res :=
      runWithExecuteWrappers (.observe outerTag :: .blockRaise blockTag err :: innerWrappers)
        rowCount req
    res.dbExecCount = 0
      ∧ res.executedSql = none
      ∧ res.outcome = .raised err
      ∧ res.trace = ["enter:" ++ outerTag, "enter:" ++ blockTag, "raise:" ++ err, "exit:" ++ outerTag] := by
  simp [runWithExecuteWrappers, djangoCompose_cons, applyWrapper]

theorem short_circuit_prevents_db_exec_and_double_run
    (tag : String)
    (innerWrappers : List WrapperAction)
    (rowCount : String → List String → Nat)
    (req : QueryReq) :
    let res := runWithExecuteWrappers (.shortCircuit tag :: innerWrappers) rowCount req
    res.dbExecCount = 0
      ∧ res.executedSql = none
      ∧ res.outcome = .shortCircuited
      ∧ res.trace = ["enter:" ++ tag, "short_circuit:" ++ tag] := by
  simp [runWithExecuteWrappers, djangoCompose_cons, applyWrapper]

/-! ### Part 5: Routing Guarantees -/

theorem active_wrappers_bypass_fused_plan_keep_direct_wire
    (cfg : Wave17RouteConfig)
    (hDirect : cfg.directDriverEnabled = true)
    (hVendor : cfg.supportedVendor = true)
    (hTypes : cfg.typesAndParamsSupported = true)
    (hNotDebug : cfg.debugCursorOrLogged = false)
    (hSess : cfg.isUnifiedSession = true ∨ cfg.sessionEligible = true)
    (hWrap : cfg.hasExecuteWrappers = true) :
    selectWireExecMode cfg = .sqlCompiledDirectWire := by
  rcases hSess with hU | hE
  · simp [selectWireExecMode, hDirect, hVendor, hTypes, hNotDebug, hU, hWrap]
  · simp [selectWireExecMode, hDirect, hVendor, hTypes, hNotDebug, hE, hWrap]

theorem debug_cursor_always_defers_for_capture_queries
    (cfg : Wave17RouteConfig)
    (hDebug : cfg.debugCursorOrLogged = true) :
    selectWireExecMode cfg = .djangoDebugCursor := by
  simp [selectWireExecMode, hDebug]

#print axioms empty_wrappers_equals_direct_wire
#print axioms djangoCompose_cons
#print axioms two_wrappers_lifo_order
#print axioms pure_observer_preserves_sql_params_outcome
#print axioms pure_observer_chain_preserves_sql_params_outcome
#print axioms sql_mutator_propagates_to_rust_wire
#print axioms sqlcommenter_append_reaches_rust_wire
#print axioms sqlcommenter_prepend_reaches_rust_wire
#print axioms param_mutator_propagates_to_rust_wire
#print axioms blocker_raise_prevents_db_exec_and_propagates_error
#print axioms outer_observer_around_blocker_never_executes_db
#print axioms short_circuit_prevents_db_exec_and_double_run
#print axioms active_wrappers_bypass_fused_plan_keep_direct_wire
#print axioms debug_cursor_always_defers_for_capture_queries

end Stochelo.Wave17ExecuteWrappers
