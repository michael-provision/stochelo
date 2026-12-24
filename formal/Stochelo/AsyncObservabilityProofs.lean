import Stochelo.AsyncObservability

namespace Stochelo.AsyncObservability

/-!
# Async Observability, Dialect-Polymorphic `aatomic`, Composite-PK & MTI/Proxy Proofs

42 machine-checked theorems covering:
- Part 1 (Theorems 1-9): Async direct-wire query logging soundness, zero double-logging
  with `execute_wrappers`, and exact `CaptureQueriesContext` / `assertNumQueries` equivalence.
- Part 2 (Theorems 10-17): Async `execute_wrappers` LIFO composition, exception propagation,
  short-circuit payload preservation, and combined single-entry logging.
- Part 3 (Theorems 18-24): Dialect-polymorphic `aatomic` (PostgreSQL + SQLite) depth tracking,
  savepoint push/release/rollback conservation, nested `durable=True` rejection, and zero
  connection/lock leak on cancellation.
- Part 4 (Theorems 25-42): Composite-PK binary and n-ary lexicographic tuple expansion, 3VL
  non-null reduction, Proxy concrete-table identity and write invariant preservation, and MTI
  projection cardinality, field fidelity, and parent-update integrity.
-/

/-! ### Part 1: Async Direct-Wire Query Logging & `CaptureQueriesContext` Soundness -/

theorem async_logged_records_exact_single_entry
    (st : AsyncLogState) (ev : AsyncQueryEvent)
    (hlog : ev.queriesLogged = true) :
    let tr := execAsyncObserved st ev
    tr.nextState.queriesLog = st.queriesLog ++ [mkLogEntry ev]
      ∧ tr.wireLogCount + tr.wrapperLogCount + tr.cursorLogCount = 1
      ∧ tr.outcome = ev.outcome := by
  unfold execAsyncObserved
  cases ev.useDirectWire <;> cases ev.hasExecuteWrappers <;> simp [hlog]

theorem async_logged_exception_records_exact_single_entry
    (st : AsyncLogState) (ev : AsyncQueryEvent) (err : String)
    (hlog : ev.queriesLogged = true)
    (herr : ev.outcome = .raised err) :
    let tr := execAsyncObserved st ev
    tr.nextState.queriesLog =
      st.queriesLog ++ [{ sql := ev.sql, params := ev.params, durationUs := ev.durationUs, ok := false }]
      ∧ tr.wireLogCount + tr.wrapperLogCount + tr.cursorLogCount = 1
      ∧ tr.outcome = .raised err := by
  unfold execAsyncObserved mkLogEntry
  cases ev.useDirectWire <;> cases ev.hasExecuteWrappers <;> simp [hlog, herr]

theorem async_wrappers_active_zero_double_logging
    (st : AsyncLogState) (ev : AsyncQueryEvent)
    (hwrap : ev.hasExecuteWrappers = true) :
    let tr := execAsyncObserved st ev
    tr.wrapperLogCount = 0
      ∧ tr.wireLogCount + tr.wrapperLogCount + tr.cursorLogCount =
          if ev.queriesLogged then 1 else 0 := by
  unfold execAsyncObserved
  cases ev.useDirectWire <;> cases ev.queriesLogged <;> simp [hwrap]

theorem async_unlogged_zero_log_writes
    (st : AsyncLogState) (ev : AsyncQueryEvent)
    (hunlog : ev.queriesLogged = false) :
    let tr := execAsyncObserved st ev
    tr.nextState = st
      ∧ tr.wireLogCount = 0
      ∧ tr.wrapperLogCount = 0
      ∧ tr.cursorLogCount = 0 := by
  unfold execAsyncObserved
  cases ev.useDirectWire <;> cases ev.hasExecuteWrappers <;> simp [hunlog]

theorem async_single_step_matches_django_debug_cursor
    (st : AsyncLogState) (ev : AsyncQueryEvent) :
    (execAsyncObserved st ev).nextState = djangoDebugCursorExec st ev := by
  unfold execAsyncObserved djangoDebugCursorExec
  cases ev.useDirectWire <;> cases ev.hasExecuteWrappers <;> cases ev.queriesLogged <;> simp

theorem async_batch_matches_django_debug_cursor
    (evs : List AsyncQueryEvent) :
    ∀ (st : AsyncLogState),
      execAsyncBatch st evs = djangoDebugCursorBatch st evs := by
  induction evs with
  | nil =>
    intro st
    rfl
  | cons ev rest ih =>
    intro st
    unfold execAsyncBatch djangoDebugCursorBatch
    rw [async_single_step_matches_django_debug_cursor]
    exact ih _

private theorem django_batch_log_append
    (evs : List AsyncQueryEvent) :
    ∀ (st : AsyncLogState),
      (djangoDebugCursorBatch st evs).queriesLog =
        st.queriesLog ++ (evs.filter (fun e => e.queriesLogged)).map mkLogEntry := by
  induction evs with
  | nil =>
    intro st
    simp [djangoDebugCursorBatch]
  | cons ev rest ih =>
    intro st
    unfold djangoDebugCursorBatch djangoDebugCursorExec
    cases hlog : ev.queriesLogged with
    | true =>
      simp only [↓reduceIte, List.filter_cons, hlog, List.map_cons]
      rw [ih]
      simp [List.append_assoc]
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte, List.filter_cons, hlog]
      exact ih st

theorem capture_queries_count_exact_equivalence
    (st : AsyncLogState) (evs : List AsyncQueryEvent) :
    captureQueriesCount st (execAsyncBatch st evs) =
      captureQueriesCount st (djangoDebugCursorBatch st evs)
    ∧ captureQueriesCount st (execAsyncBatch st evs) =
      (evs.filter (fun e => e.queriesLogged)).length := by
  rw [async_batch_matches_django_debug_cursor]
  refine ⟨rfl, ?_⟩
  unfold captureQueriesCount
  rw [django_batch_log_append]
  simp

theorem capture_queries_slice_exact_equivalence
    (st : AsyncLogState) (evs : List AsyncQueryEvent) :
    captureQueriesSlice st (execAsyncBatch st evs) =
      captureQueriesSlice st (djangoDebugCursorBatch st evs)
    ∧ captureQueriesSlice st (execAsyncBatch st evs) =
      (evs.filter (fun e => e.queriesLogged)).map mkLogEntry := by
  rw [async_batch_matches_django_debug_cursor]
  refine ⟨rfl, ?_⟩
  unfold captureQueriesSlice
  rw [django_batch_log_append]
  simp

theorem assert_num_queries_exact_equivalence
    (expected : Nat) (st : AsyncLogState) (evs : List AsyncQueryEvent) :
    assertNumQueriesHolds expected st (execAsyncBatch st evs) =
      assertNumQueriesHolds expected st (djangoDebugCursorBatch st evs)
    ∧ ((∀ e ∈ evs, e.queriesLogged = true) →
        assertNumQueriesHolds evs.length st (execAsyncBatch st evs) = true) := by
  refine ⟨?_, ?_⟩
  · unfold assertNumQueriesHolds
    rw [(capture_queries_count_exact_equivalence st evs).1]
  · intro hall
    unfold assertNumQueriesHolds
    rw [(capture_queries_count_exact_equivalence st evs).2]
    have hfilt : evs.filter (fun e => e.queriesLogged) = evs :=
      List.filter_eq_self.mpr hall
    simp [hfilt]

/-! ### Part 2: Async `execute_wrappers` Composition Soundness -/

theorem composeAsyncWrappers_nil (base : AsyncQueryReq → AsyncWrapState) :
    composeAsyncWrappers [] base = base := by
  rfl

theorem composeAsyncWrappers_cons
    (w : AsyncWrapper) (ws : List AsyncWrapper)
    (base : AsyncQueryReq → AsyncWrapState) :
    composeAsyncWrappers (w :: ws) base =
      applyAsyncWrapper w (composeAsyncWrappers ws base) := by
  unfold composeAsyncWrappers
  rw [List.reverse_cons, List.foldl_append]
  rfl

theorem async_wrappers_lifo_three_deep
    (a b c : String)
    (execDb : String → List String → AsyncWrapOutcome)
    (req : AsyncQueryReq)
    (vals : List Nat)
    (hok : execDb req.sql req.params = .rows vals) :
    (composeAsyncWrappers [.observe a, .observe b, .observe c] (asyncWireBase execDb) req).trace =
      ["enter:" ++ a, "enter:" ++ b, "enter:" ++ c, "db:async_wire",
       "exit:" ++ c, "exit:" ++ b, "exit:" ++ a] := by
  simp [composeAsyncWrappers_cons, composeAsyncWrappers_nil,
    applyAsyncWrapper, asyncWireBase, exitMarker, hok]

theorem async_wrappers_exception_propagates_from_db
    (wrappers : List AsyncWrapper)
    (hPass : ∀ w ∈ wrappers, isAsyncPassThrough w = true)
    (execDb : String → List String → AsyncWrapOutcome)
    (err : String)
    (hDbErr : ∀ s ps, execDb s ps = .raised err) :
    ∀ (req : AsyncQueryReq),
      let st := composeAsyncWrappers wrappers (asyncWireBase execDb) req
      st.outcome = .raised err ∧ st.dbExecCount = 1 := by
  induction wrappers with
  | nil =>
    intro req
    simp [composeAsyncWrappers_nil, asyncWireBase, hDbErr]
  | cons w ws ih =>
    intro req
    have hw : isAsyncPassThrough w = true := hPass w (by simp)
    have hws : ∀ u ∈ ws, isAsyncPassThrough u = true := fun u hu => hPass u (by simp [hu])
    rw [composeAsyncWrappers_cons]
    cases w with
    | observe tag =>
      simpa [applyAsyncWrapper] using ih hws req
    | mutateSql tag f =>
      simpa [applyAsyncWrapper] using ih hws { req with sql := f req.sql }
    | mutateParams tag g =>
      simpa [applyAsyncWrapper] using ih hws { req with params := g req.params }
    | blockRaise _ _ => simp [isAsyncPassThrough] at hw
    | shortCircuit _ _ => simp [isAsyncPassThrough] at hw

theorem async_wrappers_exception_from_inner_blocker_propagates_and_skips_db
    (outerTag blockTag err : String)
    (innerWrappers : List AsyncWrapper)
    (execDb : String → List String → AsyncWrapOutcome)
    (req : AsyncQueryReq) :
    let st :=
      composeAsyncWrappers (.observe outerTag :: .blockRaise blockTag err :: innerWrappers)
        (asyncWireBase execDb) req
    st.dbExecCount = 0
      ∧ st.executedSql = none
      ∧ st.outcome = .raised err
      ∧ st.trace =
          ["enter:" ++ outerTag, "enter:" ++ blockTag, "raise:" ++ err, "unwind:" ++ outerTag] := by
  simp [composeAsyncWrappers_cons, applyAsyncWrapper, exitMarker]

theorem async_wrappers_short_circuit_preserves_payload_and_skips_db
    (outerTag scTag : String)
    (payload : List Nat)
    (innerWrappers : List AsyncWrapper)
    (execDb : String → List String → AsyncWrapOutcome)
    (req : AsyncQueryReq) :
    let st :=
      composeAsyncWrappers (.observe outerTag :: .shortCircuit scTag payload :: innerWrappers)
        (asyncWireBase execDb) req
    st.dbExecCount = 0
      ∧ st.executedSql = none
      ∧ st.outcome = .shortCircuited payload
      ∧ st.trace =
          ["enter:" ++ outerTag, "enter:" ++ scTag, "short_circuit:" ++ scTag, "exit:" ++ outerTag] := by
  simp [composeAsyncWrappers_cons, applyAsyncWrapper, exitMarker]

theorem async_wrappers_short_circuit_chain_preserves_payload
    (outers : List AsyncWrapper)
    (hObs : ∀ w ∈ outers, isAsyncObserver w = true)
    (scTag : String)
    (payload : List Nat)
    (inners : List AsyncWrapper)
    (execDb : String → List String → AsyncWrapOutcome) :
    ∀ (req : AsyncQueryReq),
      let st :=
        composeAsyncWrappers (outers ++ (.shortCircuit scTag payload :: inners))
          (asyncWireBase execDb) req
      st.dbExecCount = 0
        ∧ st.executedSql = none
        ∧ st.outcome = .shortCircuited payload := by
  induction outers with
  | nil =>
    intro req
    simp [composeAsyncWrappers_cons, applyAsyncWrapper]
  | cons w ws ih =>
    intro req
    have hw : isAsyncObserver w = true := hObs w (by simp)
    have hws : ∀ u ∈ ws, isAsyncObserver u = true := fun u hu => hObs u (by simp [hu])
    cases w with
    | observe tag =>
      simpa [List.cons_append, composeAsyncWrappers_cons, applyAsyncWrapper] using ih hws req
    | mutateSql _ _ => simp [isAsyncObserver] at hw
    | mutateParams _ _ => simp [isAsyncObserver] at hw
    | blockRaise _ _ => simp [isAsyncObserver] at hw
    | shortCircuit _ _ => simp [isAsyncObserver] at hw

theorem async_wrappers_with_logging_single_entry_never_double_logs
    (wrappers : List AsyncWrapper)
    (execDb : String → List String → AsyncWrapOutcome)
    (queriesLogged : Bool)
    (durationUs : Nat)
    (req : AsyncQueryReq) :
    let st := runAsyncWithWrappersAndLogging wrappers execDb queriesLogged durationUs req
    st.logEntries.length = if queriesLogged then 1 else 0 := by
  unfold runAsyncWithWrappersAndLogging
  cases queriesLogged with
  | true => simp
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    have hzero : ∀ (ws : List AsyncWrapper) (q : AsyncQueryReq),
        (composeAsyncWrappers ws (asyncWireBase execDb) q).logEntries = [] := by
      intro ws
      induction ws with
      | nil =>
        intro q
        simp [composeAsyncWrappers_nil, asyncWireBase]
      | cons w rest ih =>
        intro q
        rw [composeAsyncWrappers_cons]
        cases w with
        | observe _ => simpa [applyAsyncWrapper] using ih q
        | mutateSql _ f => simpa [applyAsyncWrapper] using ih { q with sql := f q.sql }
        | mutateParams _ g => simpa [applyAsyncWrapper] using ih { q with params := g q.params }
        | blockRaise _ _ => simp [applyAsyncWrapper]
        | shortCircuit _ _ => simp [applyAsyncWrapper]
    simp [hzero wrappers req]

/-! ### Part 3: Dialect-Polymorphic `aatomic` (PostgreSQL + SQLite) State Machine -/

theorem acquire_release_conserves_resources
    (d : Dialect)
    (r rAcq : DialectResourceState)
    (cid : Nat)
    (reusable : Bool)
    (hinv : dialectResourceInv r)
    (hacq : acquireResource d r = some (cid, rAcq)) :
    let rDone := releaseResource d rAcq cid reusable
    resourcesHeld d rDone = resourcesHeld d r
      ∧ dialectResourceInv rDone
      ∧ (d = .sqlite → rDone.sqliteLockHeld = false ∧ rDone.sqliteActiveConns = 0) := by
  cases d with
  | postgres =>
    unfold acquireResource at hacq
    by_cases hlt : r.pgActive < r.pgMaxSize
    · simp only [hlt, ↓reduceIte] at hacq
      cases hidle : r.pgIdle with
      | nil =>
        rw [hidle] at hacq
        simp only [Option.some.injEq, Prod.mk.injEq] at hacq
        rcases hacq with ⟨_, rfl⟩
        unfold dialectResourceInv at hinv
        unfold releaseResource resourcesHeld dialectResourceInv
        simp only [hidle, List.length_nil] at hinv ⊢
        split
        · rename_i hcond
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hcond
          simp only [List.length_cons, List.length_nil]
          exact ⟨by omega, by omega, fun h => by cases h⟩
        · simp only [List.length_nil]
          exact ⟨by omega, by omega, fun h => by cases h⟩
      | cons c rest =>
        rw [hidle] at hacq
        simp only [Option.some.injEq, Prod.mk.injEq] at hacq
        rcases hacq with ⟨_, rfl⟩
        unfold dialectResourceInv at hinv
        unfold releaseResource resourcesHeld dialectResourceInv
        simp only [hidle, List.length_cons] at hinv ⊢
        split
        · rename_i hcond
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hcond
          simp only [List.length_cons]
          exact ⟨by omega, by omega, fun h => by cases h⟩
        · dsimp only
          exact ⟨by omega, by omega, fun h => by cases h⟩
    · simp only [hlt, ↓reduceIte] at hacq
      cases hacq
  | sqlite =>
    unfold acquireResource at hacq
    by_cases hfree : (!r.sqliteLockHeld && (r.sqliteActiveConns == 0)) = true
    · simp only [hfree, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hacq
      rcases hacq with ⟨_, rfl⟩
      have hlock : r.sqliteLockHeld = false := by
        simp only [Bool.and_eq_true, Bool.not_eq_true'] at hfree
        exact hfree.1
      have hact : r.sqliteActiveConns = 0 := by
        simp only [Bool.and_eq_true, beq_iff_eq] at hfree
        exact hfree.2
      unfold dialectResourceInv at hinv
      unfold releaseResource resourcesHeld dialectResourceInv
      cases reusable <;> simp [hlock, hact, hinv]
    · simp only [hfree, Bool.false_eq_true, ↓reduceIte] at hacq
      cases hacq

theorem execDialectBody_preserves_depth_and_savepoint_stack
    (body : AatomicBody) :
    ∀ (sess : TxSession),
      let res := execDialectBody sess body
      res.2.txDepth = sess.txDepth
        ∧ res.2.savepoints = sess.savepoints
        ∧ res.2.dialect = sess.dialect
        ∧ res.2.connId = sess.connId
        ∧ res.2.baseDb = sess.baseDb := by
  induction body with
  | noop =>
    intro sess
    simp [execDialectBody]
  | mutate m =>
    intro sess
    simp [execDialectBody]
  | fail sig =>
    intro sess
    cases sig <;> simp [execDialectBody]
  | seq first second ih1 ih2 =>
    intro sess
    unfold execDialectBody
    have h1 := ih1 sess
    rcases hfirst : execDialectBody sess first with ⟨sig1, sess1⟩
    rw [hfirst] at h1
    dsimp only at h1 ⊢
    cases sig1 with
    | normal =>
      have h2 := ih2 sess1
      exact ⟨h2.1.trans h1.1, h2.2.1.trans h1.2.1, h2.2.2.1.trans h1.2.2.1,
             h2.2.2.2.1.trans h1.2.2.2.1, h2.2.2.2.2.trans h1.2.2.2.2⟩
    | raised => exact h1
    | durableNestedRejected => exact h1
    | cancelled => exact h1
  | nested savepoint durable catchRaised inner ih =>
    intro sess
    unfold execDialectBody
    by_cases hdur : (!isDurableAllowed sess.txDepth durable) = true
    · simp only [hdur, ↓reduceIte]
      cases catchRaised <;> simp
    · simp only [hdur, Bool.false_eq_true, ↓reduceIte]
      cases savepoint with
      | true =>
        simp only [↓reduceIte]
        have hInner := ih (pushSavepoint sess)
        rcases hrun : execDialectBody (pushSavepoint sess) inner with ⟨sigInner, afterInner⟩
        rw [hrun] at hInner
        dsimp only at hInner ⊢
        have hDepth : afterInner.txDepth = sess.txDepth + 1 := by
          simpa [pushSavepoint] using hInner.1
        have hSps :
            afterInner.savepoints =
              { spId := sess.nextSpId, snapshotDb := sess.workingDb, prevNeedsRollback := sess.needsRollback }
                :: sess.savepoints := by
          simpa [pushSavepoint] using hInner.2.1
        have hDial : afterInner.dialect = sess.dialect := by
          simpa [pushSavepoint] using hInner.2.2.1
        have hConn : afterInner.connId = sess.connId := by
          simpa [pushSavepoint] using hInner.2.2.2.1
        have hBase : afterInner.baseDb = sess.baseDb := by
          simpa [pushSavepoint] using hInner.2.2.2.2
        cases sigInner with
        | normal =>
          dsimp only
          unfold popSavepoint
          rw [hSps]
          by_cases hnr : afterInner.needsRollback = true
          · simp [hnr, hDepth, hDial, hConn, hBase]
          · simp [hnr, hDepth, hDial, hConn, hBase]
        | raised =>
          cases catchRaised <;>
          · dsimp only
            unfold popSavepoint
            rw [hSps]
            simp [hDepth, hDial, hConn, hBase]
        | durableNestedRejected =>
          cases catchRaised <;>
          · dsimp only
            unfold popSavepoint
            rw [hSps]
            simp [hDepth, hDial, hConn, hBase]
        | cancelled =>
          dsimp only
          unfold popSavepoint
          rw [hSps]
          simp [hDepth, hDial, hConn, hBase]
      | false =>
        simp only [Bool.false_eq_true, ↓reduceIte]
        have hInner := ih { sess with txDepth := sess.txDepth + 1 }
        rcases hrun : execDialectBody { sess with txDepth := sess.txDepth + 1 } inner with
          ⟨sigInner, afterInner⟩
        rw [hrun] at hInner
        dsimp only at hInner ⊢
        have hDepth : afterInner.txDepth = sess.txDepth + 1 := hInner.1
        have hSps : afterInner.savepoints = sess.savepoints := hInner.2.1
        have hDial : afterInner.dialect = sess.dialect := hInner.2.2.1
        have hConn : afterInner.connId = sess.connId := hInner.2.2.2.1
        have hBase : afterInner.baseDb = sess.baseDb := hInner.2.2.2.2
        cases sigInner with
        | normal =>
          dsimp only
          unfold exitNoSavepointFrame
          simp [hDepth, hSps, hDial, hConn, hBase]
        | raised =>
          cases catchRaised <;>
          · dsimp only
            unfold exitNoSavepointFrame
            simp [hDepth, hSps, hDial, hConn, hBase]
        | durableNestedRejected =>
          cases catchRaised <;>
          · dsimp only
            unfold exitNoSavepointFrame
            simp [hDepth, hSps, hDial, hConn, hBase]
        | cancelled =>
          dsimp only
          unfold exitNoSavepointFrame
          simp [hDepth, hSps, hDial, hConn, hBase]

theorem nested_durable_always_rejected_without_state_change
    (sess : TxSession)
    (savepoint catchRaised : Bool)
    (inner : AatomicBody)
    (hNested : sess.txDepth > 0) :
    let res := execDialectBody sess (.nested savepoint true catchRaised inner)
    res.2 = sess
      ∧ res.1 = if catchRaised then .normal else .durableNestedRejected := by
  have hne : (sess.txDepth == 0) = false := by
    simp only [beq_eq_false_iff_ne]
    omega
  unfold execDialectBody isDurableAllowed
  simp only [hne, Bool.not_true, Bool.false_or, Bool.not_false, ↓reduceIte]
  cases catchRaised <;> simp

theorem top_level_durable_accepted_both_dialects
    (d : Dialect)
    (res rAcq : DialectResourceState)
    (cid : Nat)
    (db : List Mut)
    (m : Mut)
    (hacq : acquireResource d res = some (cid, rAcq)) :
    let out := runDialectAatomic d true res db (.mutate m) true
    out.outcome = .committed (db ++ [m])
      ∧ out.committedDb = db ++ [m]
      ∧ out.finalTxDepth = 0
      ∧ out.pinned = false := by
  unfold runDialectAatomic
  rw [hacq]
  simp [execDialectBody]

theorem nested_savepoint_release_and_rollback_conservation
    (sess : TxSession) (m : Mut)
    (hNoRb : sess.needsRollback = false) :
    let okRes := execDialectBody sess (.nested true false false (.mutate m))
    let errRes := execDialectBody sess (.nested true false true (.seq (.mutate m) (.fail .raised)))
    okRes.1 = .normal
      ∧ okRes.2.workingDb = sess.workingDb ++ [m]
      ∧ okRes.2.savepoints = sess.savepoints
      ∧ okRes.2.txDepth = sess.txDepth
      ∧ okRes.2.releasedSpCount = sess.releasedSpCount + 1
      ∧ errRes.1 = .normal
      ∧ errRes.2.workingDb = sess.workingDb
      ∧ errRes.2.savepoints = sess.savepoints
      ∧ errRes.2.txDepth = sess.txDepth
      ∧ errRes.2.needsRollback = false
      ∧ errRes.2.rolledBackSpCount = sess.rolledBackSpCount + 1 := by
  simp [execDialectBody, isDurableAllowed, pushSavepoint, popSavepoint, hNoRb]

theorem dialect_aatomic_zero_resource_leak_all_outcomes
    (d : Dialect)
    (durable : Bool)
    (res : DialectResourceState)
    (db : List Mut)
    (body : AatomicBody)
    (transportOk : Bool)
    (hinv : dialectResourceInv res) :
    let out := runDialectAatomic d durable res db body transportOk
    resourcesHeld d out.resources = resourcesHeld d res
      ∧ dialectResourceInv out.resources
      ∧ out.finalTxDepth = 0
      ∧ out.pinned = false := by
  unfold runDialectAatomic
  cases hacq : acquireResource d res with
  | none =>
    simp [hinv]
  | some pair =>
    rcases pair with ⟨cid, rAcq⟩
    dsimp only
    let initSess : TxSession :=
      { dialect := d, connId := cid, txDepth := 1, durable := durable
        needsRollback := false, healthy := true, baseDb := db, workingDb := db
        savepoints := [], nextSpId := 1, releasedSpCount := 0, rolledBackSpCount := 0 }
    have hDepth := (execDialectBody_preserves_depth_and_savepoint_stack body initSess).1
    rcases hrun : execDialectBody initSess body with ⟨sig, afterSess⟩
    rw [hrun] at hDepth
    dsimp only [initSess] at hDepth
    dsimp only
    cases sig with
    | normal =>
      dsimp only
      by_cases hcomm : (!afterSess.needsRollback && afterSess.healthy && transportOk) = true
      · simp only [hcomm, ↓reduceIte]
        have hrel := acquire_release_conserves_resources d res rAcq cid true hinv hacq
        exact ⟨hrel.1, hrel.2.1, by omega, trivial⟩
      · simp only [hcomm, Bool.false_eq_true, ↓reduceIte]
        have hrel := acquire_release_conserves_resources d res rAcq cid
          (afterSess.healthy && transportOk) hinv hacq
        exact ⟨hrel.1, hrel.2.1, by omega, trivial⟩
    | raised =>
      dsimp only
      have hrel := acquire_release_conserves_resources d res rAcq cid
        (afterSess.healthy && transportOk) hinv hacq
      exact ⟨hrel.1, hrel.2.1, by omega, rfl⟩
    | durableNestedRejected =>
      dsimp only
      have hrel := acquire_release_conserves_resources d res rAcq cid
        (afterSess.healthy && transportOk) hinv hacq
      exact ⟨hrel.1, hrel.2.1, by omega, rfl⟩
    | cancelled =>
      dsimp only
      have hrel := acquire_release_conserves_resources d res rAcq cid false hinv hacq
      exact ⟨hrel.1, hrel.2.1, by omega, rfl⟩

theorem dialect_aatomic_cancellation_zero_leak_both_dialects
    (d : Dialect)
    (durable : Bool)
    (res rAcq : DialectResourceState)
    (cid : Nat)
    (db : List Mut)
    (m : Mut)
    (transportOk : Bool)
    (hinv : dialectResourceInv res)
    (hacq : acquireResource d res = some (cid, rAcq)) :
    let out := runDialectAatomic d durable res db (.seq (.mutate m) (.fail .cancelled)) transportOk
    out.outcome = .rolledBack .cancelled true
      ∧ out.committedDb = db
      ∧ out.finalTxDepth = 0
      ∧ out.pinned = false
      ∧ resourcesHeld d out.resources = resourcesHeld d res
      ∧ (d = .sqlite → out.resources.sqliteLockHeld = false ∧ out.resources.sqliteActiveConns = 0)
      ∧ (d = .postgres → out.resources.pgDiscarded = res.pgDiscarded + 1) := by
  have hrel := acquire_release_conserves_resources d res rAcq cid false hinv hacq
  have hpgDisc : d = .postgres → (releaseResource d rAcq cid false).pgDiscarded = res.pgDiscarded + 1 := by
    intro hpg
    subst hpg
    unfold acquireResource at hacq
    by_cases hlt : res.pgActive < res.pgMaxSize
    · simp only [hlt, ↓reduceIte] at hacq
      cases hidle : res.pgIdle with
      | nil =>
        rw [hidle] at hacq
        simp only [Option.some.injEq, Prod.mk.injEq] at hacq
        rcases hacq with ⟨_, rfl⟩
        simp [releaseResource]
      | cons c rest =>
        rw [hidle] at hacq
        simp only [Option.some.injEq, Prod.mk.injEq] at hacq
        rcases hacq with ⟨_, rfl⟩
        simp [releaseResource]
    · simp only [hlt, ↓reduceIte] at hacq
      cases hacq
  unfold runDialectAatomic
  rw [hacq]
  dsimp only
  simp only [execDialectBody]
  exact ⟨trivial, trivial, trivial, trivial, hrel.1, hrel.2.2, hpgDisc⟩

/-! ### Part 4: Composite-PK Tuple Expansion & MTI / Proxy Projection Soundness -/

theorem composite_pk_eq2_expansion (a b x y : Int) :
    (a, b) = (x, y) ↔ a = x ∧ b = y := by
  simp

private theorem int_compare_eq_lt (a x : Int) : compare a x = .lt ↔ a < x := by
  change (if a < x then Ordering.lt else if a = x then Ordering.eq else Ordering.gt) = .lt ↔ a < x
  split <;> rename_i h1
  · simp [h1]
  · split <;> simp [h1]

private theorem int_compare_eq_eq (a x : Int) : compare a x = .eq ↔ a = x := by
  change (if a < x then Ordering.lt else if a = x then Ordering.eq else Ordering.gt) = .eq ↔ a = x
  split <;> rename_i h1
  · constructor
    · intro h; cases h
    · intro h; omega
  · split <;> rename_i h2
    · exact ⟨fun _ => h2, fun _ => rfl⟩
    · constructor
      · intro h; cases h
      · intro h; exact absurd h h2

private theorem int_compare_eq_gt (a x : Int) : compare a x = .gt ↔ x < a := by
  change (if a < x then Ordering.lt else if a = x then Ordering.eq else Ordering.gt) = .gt ↔ x < a
  split <;> rename_i h1
  · constructor
    · intro h; cases h
    · intro h; omega
  · split <;> rename_i h2
    · constructor
      · intro h; cases h
      · intro h; omega
    · constructor
      · intro _; omega
      · intro _; rfl

theorem composite_pk_lt2_expansion (a b x y : Int) :
    sqlTupleCmp2 a b x y = .lt ↔ a < x ∨ (a = x ∧ b < y) := by
  unfold sqlTupleCmp2
  cases h : compare a x with
  | lt =>
    have hlt : a < x := (int_compare_eq_lt a x).mp h
    simp [hlt]
  | eq =>
    have heq : a = x := (int_compare_eq_eq a x).mp h
    rw [int_compare_eq_lt]
    constructor
    · intro hby; exact Or.inr ⟨heq, hby⟩
    · intro hor
      rcases hor with hax | ⟨_, hby⟩
      · omega
      · exact hby
  | gt =>
    have hgt : x < a := (int_compare_eq_gt a x).mp h
    constructor
    · intro hc; cases hc
    · intro hor
      rcases hor with hax | ⟨hax, _⟩ <;> omega

theorem composite_pk_le2_expansion (a b x y : Int) :
    (sqlTupleCmp2 a b x y = .lt ∨ sqlTupleCmp2 a b x y = .eq) ↔ a < x ∨ (a = x ∧ b ≤ y) := by
  unfold sqlTupleCmp2
  cases h : compare a x with
  | lt =>
    have hlt : a < x := (int_compare_eq_lt a x).mp h
    simp [hlt]
  | eq =>
    have heq : a = x := (int_compare_eq_eq a x).mp h
    rw [int_compare_eq_lt, int_compare_eq_eq]
    constructor
    · intro hor
      rcases hor with hlt | hbeq
      · exact Or.inr ⟨heq, by omega⟩
      · exact Or.inr ⟨heq, by omega⟩
    · intro hor
      rcases hor with hax | ⟨_, hble⟩
      · omega
      · omega
  | gt =>
    have hgt : x < a := (int_compare_eq_gt a x).mp h
    constructor
    · intro hor
      rcases hor with hc | hc <;> cases hc
    · intro hor
      rcases hor with hax | ⟨hax, _⟩ <;> omega

theorem composite_pk_gt2_expansion (a b x y : Int) :
    sqlTupleCmp2 a b x y = .gt ↔ x < a ∨ (a = x ∧ y < b) := by
  unfold sqlTupleCmp2
  cases h : compare a x with
  | lt =>
    have hlt : a < x := (int_compare_eq_lt a x).mp h
    constructor
    · intro hc; cases hc
    · intro hor
      rcases hor with hxa | ⟨hax, _⟩ <;> omega
  | eq =>
    have heq : a = x := (int_compare_eq_eq a x).mp h
    rw [int_compare_eq_gt]
    constructor
    · intro hyb; exact Or.inr ⟨heq, hyb⟩
    · intro hor
      rcases hor with hxa | ⟨_, hyb⟩
      · omega
      · exact hyb
  | gt =>
    have hgt : x < a := (int_compare_eq_gt a x).mp h
    simp [hgt]

theorem composite_pk_in2_expansion (a b : Int) (ks : List (Int × Int)) :
    (a, b) ∈ ks ↔ ∃ p ∈ ks, a = p.1 ∧ b = p.2 := by
  constructor
  · intro hmem
    exact ⟨(a, b), hmem, rfl, rfl⟩
  · intro hex
    rcases hex with ⟨⟨x, y⟩, hmem, ha, hb⟩
    subst ha
    subst hb
    exact hmem

theorem composite_pk_nonnull_3vl_eq_equiv (a b x y : Int) :
    sqlTupleEq2_3vl (some a) (some b) (some x) (some y) = .t ↔ a = x ∧ b = y := by
  unfold sqlTupleEq2_3vl sqlEqOpt sqlAnd3
  by_cases ha : a = x <;> by_cases hb : b = y <;> simp [ha, hb]

theorem composite_pk_nonnull_3vl_lt_equiv (a b x y : Int) :
    sqlTupleLt2_3vl (some a) (some b) (some x) (some y) = .t ↔ a < x ∨ (a = x ∧ b < y) := by
  unfold sqlTupleLt2_3vl sqlLtOpt sqlEqOpt sqlOr3 sqlAnd3
  by_cases hax : a < x
  · simp [hax]
  · by_cases heq : a = x
    · by_cases hby : b < y
      · simp [heq, hby]
      · simp [heq, hby]
    · simp [hax, heq]

theorem composite_pk_lt2_strict_order :
    (∀ p : Int × Int, ¬ tupleLt2 p p)
    ∧ (∀ p q : Int × Int, tupleLt2 p q → ¬ tupleLt2 q p)
    ∧ (∀ p q r : Int × Int, tupleLt2 p q → tupleLt2 q r → tupleLt2 p r) := by
  refine ⟨?_, ?_, ?_⟩
  · intro ⟨a, b⟩ h
    unfold tupleLt2 at h
    rcases h with hlt | ⟨_, hlt⟩ <;> omega
  · intro ⟨a, b⟩ ⟨x, y⟩ hpq hqp
    unfold tupleLt2 at hpq hqp
    rcases hpq with h1 | ⟨h1, h2⟩ <;> rcases hqp with h3 | ⟨h3, h4⟩ <;> omega
  · intro ⟨a, b⟩ ⟨x, y⟩ ⟨u, v⟩ hpq hqr
    unfold tupleLt2 at hpq hqr ⊢
    rcases hpq with h1 | ⟨h1, h2⟩
    · rcases hqr with h3 | ⟨h3, _⟩
      · exact Or.inl (by omega)
      · exact Or.inl (by omega)
    · rcases hqr with h3 | ⟨h3, h4⟩
      · exact Or.inl (by omega)
      · exact Or.inr ⟨by omega, by omega⟩

theorem composite_pk_nary_lt_step (a x : Int) (as xs : List Int) :
    tupleLtList (a :: as) (x :: xs) ↔ a < x ∨ (a = x ∧ tupleLtList as xs) := by
  rfl

theorem composite_pk_nary_lt_irrefl (xs : List Int) : ¬ tupleLtList xs xs := by
  induction xs with
  | nil => simp [tupleLtList]
  | cons a rest ih =>
    intro h
    unfold tupleLtList at h
    rcases h with hlt | ⟨_, hrest⟩
    · omega
    · exact ih hrest

theorem composite_pk_nary_lt_trans :
    ∀ (xs ys zs : List Int), tupleLtList xs ys → tupleLtList ys zs → tupleLtList xs zs := by
  intro xs
  induction xs with
  | nil =>
    intro ys zs hxy
    cases ys <;> simp [tupleLtList] at hxy
  | cons a as ih =>
    intro ys zs hxy hyz
    cases ys with
    | nil => simp [tupleLtList] at hxy
    | cons b bs =>
      cases zs with
      | nil => simp [tupleLtList] at hyz
      | cons c cs =>
        unfold tupleLtList at hxy hyz ⊢
        rcases hxy with hab | ⟨hab, hrest1⟩
        · rcases hyz with hbc | ⟨hbc, _⟩
          · exact Or.inl (by omega)
          · exact Or.inl (by omega)
        · rcases hyz with hbc | ⟨hbc, hrest2⟩
          · exact Or.inl (by omega)
          · exact Or.inr ⟨by omega, ih bs cs hrest1 hrest2⟩

/-! #### Proxy Model Concrete-Table Identity & Write Invariant Preservation -/

theorem proxy_preserves_concrete_table_identity
    (store : String → ConcreteTable) (base : ModelSpec) (proxyName : String) :
    (proxyOf base proxyName).concreteTable = base.concreteTable
      ∧ scanModel store (proxyOf base proxyName) = scanModel store base
      ∧ ∀ r, r ∈ scanModel store (proxyOf base proxyName) ↔ r ∈ scanModel store base := by
  exact ⟨rfl, rfl, fun _ => Iff.rfl⟩

theorem proxy_insert_preserves_table_inv_and_base_visibility
    (rowPred : ConcreteRow → Prop)
    (store store' : String → ConcreteTable)
    (base : ModelSpec)
    (proxyName siblingName : String)
    (r : ConcreteRow)
    (hInv : TableInv rowPred (store base.concreteTable))
    (hRow : rowPred r)
    (hIns : insertViaModel store (proxyOf base proxyName) r = some store') :
    TableInv rowPred (store' base.concreteTable)
      ∧ r ∈ scanModel store' base
      ∧ scanModel store' (proxyOf base siblingName) = scanModel store' base := by
  unfold insertViaModel proxyOf insertConcreteRow at hIns
  dsimp only at hIns
  by_cases hany : ((store base.concreteTable).rows.any (fun existing => existing.pk == r.pk)) = true
  · simp only [hany, ↓reduceIte] at hIns
    cases hIns
  · simp only [hany, Bool.false_eq_true, ↓reduceIte, Option.some.injEq] at hIns
    subst hIns
    have hnotmem : r.pk ∉ ((store base.concreteTable).rows.map (·.pk)) := by
      intro hmem
      rw [List.mem_map] at hmem
      rcases hmem with ⟨e, he, hpk⟩
      have htrue : (store base.concreteTable).rows.any (fun existing => existing.pk == r.pk) = true :=
        List.any_eq_true.mpr ⟨e, he, by simp [hpk]⟩
      exact hany htrue
    refine ⟨?_, ?_, rfl⟩
    · unfold TableInv updateTableStore
      simp only [beq_self_eq_true, ↓reduceIte, List.map_cons, List.nodup_cons]
      refine ⟨⟨hnotmem, hInv.1⟩, ?_⟩
      intro x hx
      cases hx with
      | head => exact hRow
      | tail _ htail => exact hInv.2 x htail
    · unfold scanModel updateTableStore
      simp

theorem proxy_update_preserves_table_inv
    (rowPred : ConcreteRow → Prop)
    (store : String → ConcreteTable)
    (base : ModelSpec)
    (proxyName : String)
    (pk : Nat)
    (f : Int → Int)
    (hInv : TableInv rowPred (store base.concreteTable))
    (hPres : ∀ r, rowPred r → rowPred { r with payload := f r.payload }) :
    let store' := updateViaModel store (proxyOf base proxyName) pk f
    TableInv rowPred (store' base.concreteTable)
      ∧ scanModel store' (proxyOf base proxyName) = scanModel store' base := by
  have hpks :
      ((updateConcreteRow (store base.concreteTable) pk f).rows.map (·.pk)) =
        ((store base.concreteTable).rows.map (·.pk)) := by
    unfold updateConcreteRow
    rw [List.map_map]
    apply List.map_congr_left
    intro r _
    change (if r.pk == pk then { r with payload := f r.payload } else r).pk = r.pk
    split <;> rfl
  refine ⟨?_, rfl⟩
  unfold TableInv updateViaModel proxyOf updateTableStore
  simp only [beq_self_eq_true, ↓reduceIte]
  refine ⟨?_, ?_⟩
  · rw [hpks]
    exact hInv.1
  · intro r hr
    unfold updateConcreteRow at hr
    rw [List.mem_map] at hr
    rcases hr with ⟨orig, horig, rfl⟩
    by_cases h : (orig.pk == pk) = true
    · simp only [h, ↓reduceIte]
      exact hPres orig (hInv.2 orig horig)
    · simp only [h, Bool.false_eq_true, ↓reduceIte]
      exact hInv.2 orig horig

private theorem nodup_map_filter {α β : Type} (p : α → Bool) (f : α → β) (l : List α)
    (h : (l.map f).Nodup) : ((l.filter p).map f).Nodup := by
  induction l with
  | nil => simp
  | cons a rest ih =>
    simp only [List.map_cons, List.nodup_cons] at h
    rcases h with ⟨hnotmem, hrest⟩
    simp only [List.filter_cons]
    cases p a with
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      exact ih hrest
    | true =>
      simp only [↓reduceIte, List.map_cons, List.nodup_cons]
      refine ⟨?_, ih hrest⟩
      intro hmem
      rw [List.mem_map] at hmem
      rcases hmem with ⟨x, hx, hfx⟩
      have hxOrig : x ∈ rest := (List.mem_filter.mp hx).1
      exact hnotmem (List.mem_map.mpr ⟨x, hxOrig, hfx⟩)

theorem proxy_delete_preserves_table_inv
    (rowPred : ConcreteRow → Prop)
    (store : String → ConcreteTable)
    (base : ModelSpec)
    (proxyName : String)
    (pk : Nat)
    (hInv : TableInv rowPred (store base.concreteTable)) :
    let store' := deleteViaModel store (proxyOf base proxyName) pk
    TableInv rowPred (store' base.concreteTable)
      ∧ (∀ r ∈ scanModel store' base, r.pk ≠ pk)
      ∧ scanModel store' (proxyOf base proxyName) = scanModel store' base := by
  refine ⟨?_, ?_, rfl⟩
  · unfold TableInv deleteViaModel proxyOf updateTableStore deleteConcreteRow
    simp only [beq_self_eq_true, ↓reduceIte]
    refine ⟨nodup_map_filter _ _ _ hInv.1, ?_⟩
    intro r hr
    exact hInv.2 r (List.mem_filter.mp hr).1
  · intro r hr
    unfold scanModel deleteViaModel proxyOf updateTableStore deleteConcreteRow at hr
    simp only [beq_self_eq_true, ↓reduceIte, List.mem_filter, bne_iff_ne, ne_eq] at hr
    exact hr.2

/-! #### Multi-Table Inheritance (MTI) Join Cardinality & Projection Soundness -/

private theorem find_some_of_exists_parent
    (parents : List MtiParentRow) (k : Nat)
    (hex : ∃ p ∈ parents, p.pk = k) :
    ∃ p, parents.find? (fun r => r.pk == k) = some p ∧ p ∈ parents ∧ p.pk = k := by
  induction parents with
  | nil =>
    rcases hex with ⟨_, hmem, _⟩
    cases hmem
  | cons p rest ih =>
    by_cases hpk : (p.pk == k) = true
    · refine ⟨p, ?_, List.Mem.head _, beq_iff_eq.mp hpk⟩
      simp [List.find?, hpk]
    · have hexRest : ∃ q ∈ rest, q.pk = k := by
        rcases hex with ⟨q, hmem, hq⟩
        cases hmem with
        | head => exact absurd (beq_iff_eq.mpr hq) hpk
        | tail _ htail => exact ⟨q, htail, hq⟩
      rcases ih hexRest with ⟨found, hfind, hmem, hfk⟩
      refine ⟨found, ?_, List.Mem.tail _ hmem, hfk⟩
      simp [List.find?, hpk, hfind]

private theorem parent_unique_of_nodup
    (parents : List MtiParentRow)
    (hnodup : (parents.map (·.pk)).Nodup)
    (p q : MtiParentRow)
    (hp : p ∈ parents) (hq : q ∈ parents)
    (hpk : p.pk = q.pk) : p = q := by
  induction parents with
  | nil => cases hp
  | cons a rest ih =>
    simp only [List.map_cons, List.nodup_cons] at hnodup
    rcases hnodup with ⟨hnotmem, hrest⟩
    cases hp with
    | head =>
      cases hq with
      | head => rfl
      | tail _ hqtail =>
        exfalso
        exact hnotmem (List.mem_map.mpr ⟨q, hqtail, hpk.symm⟩)
    | tail _ hptail =>
      cases hq with
      | head =>
        exfalso
        exact hnotmem (List.mem_map.mpr ⟨p, hptail, hpk⟩)
      | tail _ hqtail =>
        exact ih hrest hptail hqtail

private theorem mti_projection_exact_cardinality_of_fk
    (parents : List MtiParentRow) (children : List MtiChildRow)
    (hFk : ∀ c ∈ children, ∃ p ∈ parents, p.pk = c.parentPtr) :
    (projectMti parents children).length = children.length := by
  induction children with
  | nil => simp [projectMti]
  | cons c rest ih =>
    have hex : ∃ p ∈ parents, p.pk = c.parentPtr := hFk c (List.Mem.head _)
    rcases find_some_of_exists_parent parents c.parentPtr hex with ⟨p, hfind, _, _⟩
    unfold projectMti
    simp only [List.filterMap_cons, hfind, Option.map_some, List.length_cons]
    have hSub : ∀ x ∈ rest, ∃ q ∈ parents, q.pk = x.parentPtr :=
      fun x hx => hFk x (List.Mem.tail _ hx)
    have hRec := ih hSub
    unfold projectMti at hRec
    omega

theorem mti_projection_exact_cardinality
    (parents : List MtiParentRow) (children : List MtiChildRow)
    (hInv : MtiTableInv parents children) :
    (projectMti parents children).length = children.length :=
  mti_projection_exact_cardinality_of_fk parents children hInv.2.2

theorem mti_projection_preserves_parent_and_child_fields
    (parents : List MtiParentRow) (children : List MtiChildRow)
    (r : MtiProjectedRow)
    (hMem : r ∈ projectMti parents children) :
    ∃ c ∈ children, ∃ p ∈ parents,
      p.pk = c.parentPtr ∧ r.pk = c.parentPtr ∧ r.parentVal = p.parentVal ∧ r.childVal = c.childVal := by
  unfold projectMti at hMem
  rw [List.mem_filterMap] at hMem
  rcases hMem with ⟨c, hcMem, hmap⟩
  cases hfind : parents.find? (fun p => p.pk == c.parentPtr) with
  | none =>
    simp [hfind] at hmap
  | some p =>
    simp only [hfind, Option.map_some, Option.some.injEq] at hmap
    have hpMem : p ∈ parents := List.mem_of_find?_eq_some hfind
    have hpPred : (p.pk == c.parentPtr) = true := by
      simpa using List.find?_some hfind
    have hpEq : p.pk = c.parentPtr := beq_iff_eq.mp hpPred
    subst hmap
    exact ⟨c, hcMem, p, hpMem, hpEq, rfl, rfl, rfl⟩

theorem mti_parent_update_preserves_inv_and_updates_projection
    (parents : List MtiParentRow) (children : List MtiChildRow)
    (pk : Nat) (newVal : Int)
    (hInv : MtiTableInv parents children) :
    let parents' := updateMtiParentVal parents pk newVal
    MtiTableInv parents' children
      ∧ (∀ r ∈ projectMti parents' children, r.pk = pk → r.parentVal = newVal) := by
  rcases hInv with ⟨hpNodup, hcNodup, hFk⟩
  have hpks : (updateMtiParentVal parents pk newVal).map (·.pk) = parents.map (·.pk) := by
    unfold updateMtiParentVal
    rw [List.map_map]
    apply List.map_congr_left
    intro p _
    change (if p.pk == pk then { p with parentVal := newVal } else p).pk = p.pk
    split <;> rfl
  refine ⟨?_, ?_⟩
  · refine ⟨?_, hcNodup, ?_⟩
    · rw [hpks]
      exact hpNodup
    · intro c hc
      rcases hFk c hc with ⟨p, hpMem, hpk⟩
      refine ⟨if p.pk == pk then { p with parentVal := newVal } else p, ?_, ?_⟩
      · unfold updateMtiParentVal
        exact List.mem_map.mpr ⟨p, hpMem, rfl⟩
      · split <;> simpa using hpk
  · intro r hr hEq
    rcases mti_projection_preserves_parent_and_child_fields
      (updateMtiParentVal parents pk newVal) children r hr with
      ⟨c, _, p', hp'Mem, hp'c, hrPk, hrVal, _⟩
    unfold updateMtiParentVal at hp'Mem
    rw [List.mem_map] at hp'Mem
    rcases hp'Mem with ⟨p, _, hp'Def⟩
    by_cases hmatch : (p.pk == pk) = true
    · simp only [hmatch, ↓reduceIte] at hp'Def
      subst hp'Def
      exact hrVal
    · simp only [hmatch, Bool.false_eq_true, ↓reduceIte] at hp'Def
      subst hp'Def
      have hpEqPk : p.pk = pk := hp'c.trans (hrPk.symm.trans hEq)
      exact absurd (beq_iff_eq.mpr hpEqPk) hmatch

#print axioms async_logged_records_exact_single_entry
#print axioms async_logged_exception_records_exact_single_entry
#print axioms async_wrappers_active_zero_double_logging
#print axioms async_unlogged_zero_log_writes
#print axioms async_single_step_matches_django_debug_cursor
#print axioms async_batch_matches_django_debug_cursor
#print axioms capture_queries_count_exact_equivalence
#print axioms capture_queries_slice_exact_equivalence
#print axioms assert_num_queries_exact_equivalence
#print axioms composeAsyncWrappers_nil
#print axioms composeAsyncWrappers_cons
#print axioms async_wrappers_lifo_three_deep
#print axioms async_wrappers_exception_propagates_from_db
#print axioms async_wrappers_exception_from_inner_blocker_propagates_and_skips_db
#print axioms async_wrappers_short_circuit_preserves_payload_and_skips_db
#print axioms async_wrappers_short_circuit_chain_preserves_payload
#print axioms async_wrappers_with_logging_single_entry_never_double_logs
#print axioms acquire_release_conserves_resources
#print axioms execDialectBody_preserves_depth_and_savepoint_stack
#print axioms nested_durable_always_rejected_without_state_change
#print axioms top_level_durable_accepted_both_dialects
#print axioms nested_savepoint_release_and_rollback_conservation
#print axioms dialect_aatomic_zero_resource_leak_all_outcomes
#print axioms dialect_aatomic_cancellation_zero_leak_both_dialects
#print axioms composite_pk_eq2_expansion
#print axioms composite_pk_lt2_expansion
#print axioms composite_pk_le2_expansion
#print axioms composite_pk_gt2_expansion
#print axioms composite_pk_in2_expansion
#print axioms composite_pk_nonnull_3vl_eq_equiv
#print axioms composite_pk_nonnull_3vl_lt_equiv
#print axioms composite_pk_lt2_strict_order
#print axioms composite_pk_nary_lt_step
#print axioms composite_pk_nary_lt_irrefl
#print axioms composite_pk_nary_lt_trans
#print axioms proxy_preserves_concrete_table_identity
#print axioms proxy_insert_preserves_table_inv_and_base_visibility
#print axioms proxy_update_preserves_table_inv
#print axioms proxy_delete_preserves_table_inv
#print axioms mti_projection_exact_cardinality
#print axioms mti_projection_preserves_parent_and_child_fields
#print axioms mti_parent_update_preserves_inv_and_updates_projection

end Stochelo.AsyncObservability
