import Stochelo.AsyncTransactions

namespace Stochelo.AsyncTransactions

/-!
# Pinned Async Transactions & Direct-Wire Debug Logging Proofs

Machine-checked proofs covering `aatomic` pinned session lifecycle,
savepoint isolation, `savepoint=False` outer rollback propagation,
concurrent task isolation, `select_for_update` transaction soundness,
and direct-wire debug query logging observability (standard axioms only):
1.  `updatePinned_self`
2.  `updatePinned_other`
3.  `poolCheckout_increments_active_and_preserves_cap`
4.  `poolReturn_decrements_active_and_preserves_cap`
5.  `execBodyOnSession_invariants`
6.  `execBodyOnSession_needsRollback_sticky`
7.  `aatomic_conserves_pool_active`
8.  `aatomic_preserves_pool_capacity`
9.  `aatomic_cancelled_discards_conn_never_returns_to_idle`
10. `exitTopLevel_all_signals_conserve_active`
11. `nested_savepoint_exception_isolates_mutations`
12. `nested_savepoint_normal_preserves_inner_and_outer_mutations`
13. `outer_aatomic_commits_after_caught_savepoint_rollback`
14. `nested_no_savepoint_exception_marks_outer_rollback`
15. `nested_no_savepoint_caught_exception_aborts_outer_commit`
16. `cancelled_never_caught_and_aborts_outer`
17. `aatomic_enter_preserves_other_task_session`
18. `aatomic_full_run_preserves_other_task_session`
19. `enterTopLevel_preserves_unique_ids`
20. `runBodyInRuntime_preserves_unique_ids`
21. `exitTopLevel_preserves_unique_ids`
22. `concurrent_tasks_never_share_pinned_session`
23. `select_for_update_in_aatomic_uses_pinned_session`
24. `select_for_update_in_sync_atomic_stochelo_pg_uses_async_pg_client`
25. `select_for_update_in_sync_atomic_foreign_delegates`
26. `select_for_update_outside_tx_rejects`
27. `select_for_update_never_uses_autocommit_pool`
28. `runtime_select_for_update_pinned_and_unpinned`
29. `debug_wire_exact_single_entry_when_logged`
30. `debug_wire_zero_double_logging`
31. `debug_wire_raised_still_logs_once`
32. `debug_wire_zero_overhead_when_unlogged`
33. `debug_wire_unpatched_stays_on_direct_wire`
34. `debug_wire_batch_exact_log_count`
35. `debug_wire_batch_zero_overhead_when_all_unlogged`
-/

/-! ### Part 1: Helper Lemmas for Task Map, Pool Accounting, and Session Invariants -/

theorem updatePinned_self
    (f : TaskId → Option PinnedSession) (t : TaskId) (v : Option PinnedSession) :
    updatePinned f t v t = v := by
  simp [updatePinned]

theorem updatePinned_other
    (f : TaskId → Option PinnedSession) (t t' : TaskId) (v : Option PinnedSession)
    (hne : t' ≠ t) :
    updatePinned f t v t' = f t' := by
  have hbeq : (t' == t) = false := beq_false_of_ne hne
  simp [updatePinned, hbeq]

theorem poolCheckout_increments_active_and_preserves_cap
    (pool pool' : AsyncPool) (cid : ConnId)
    (hcap : pool.active + pool.idle.length ≤ pool.maxSize)
    (hco : poolCheckout pool = some (cid, pool')) :
    pool'.active = pool.active + 1
    ∧ pool'.maxSize = pool.maxSize
    ∧ pool'.active + pool'.idle.length ≤ pool'.maxSize := by
  unfold poolCheckout at hco
  by_cases hlt : pool.active < pool.maxSize
  · simp only [hlt, ↓reduceIte] at hco
    cases hidle : pool.idle with
    | nil =>
      rw [hidle] at hco
      simp only [Option.some.injEq, Prod.mk.injEq] at hco
      rcases hco with ⟨_, rfl⟩
      simp only [hidle, List.length_nil] at hcap ⊢
      exact ⟨trivial, trivial, by omega⟩
    | cons c rest =>
      rw [hidle] at hco
      simp only [Option.some.injEq, Prod.mk.injEq] at hco
      rcases hco with ⟨_, rfl⟩
      simp only [hidle, List.length_cons] at hcap ⊢
      exact ⟨trivial, trivial, by omega⟩
  · simp only [hlt, ↓reduceIte] at hco
    cases hco

theorem poolReturn_decrements_active_and_preserves_cap
    (pool : AsyncPool) (cid : ConnId) (reusable : Bool)
    (hcap : pool.active + pool.idle.length ≤ pool.maxSize) :
    let pool' := poolReturn pool cid reusable
    pool'.active = pool.active - 1
    ∧ pool'.maxSize = pool.maxSize
    ∧ pool'.active + pool'.idle.length ≤ pool'.maxSize := by
  unfold poolReturn
  by_cases hcond : (reusable && decide (pool.active - 1 + pool.idle.length < pool.maxSize)) = true
  · simp only [hcond, ↓reduceIte, List.length_cons]
    have hlt : pool.active - 1 + pool.idle.length < pool.maxSize := by
      simp only [Bool.and_eq_true, decide_eq_true_eq] at hcond
      exact hcond.2
    exact ⟨trivial, trivial, by omega⟩
  · have hfalse : (reusable && decide (pool.active - 1 + pool.idle.length < pool.maxSize)) = false := by
      cases h : (reusable && decide (pool.active - 1 + pool.idle.length < pool.maxSize)) with
      | false => rfl
      | true => exact absurd h hcond
    simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
    exact ⟨trivial, trivial, by omega⟩

theorem execBodyOnSession_invariants
    (body : TxBody) :
    ∀ (sess : PinnedSession),
      let res := execBodyOnSession sess body
      res.2.connId = sess.connId
      ∧ res.2.ownerTask = sess.ownerTask
      ∧ res.2.inTx = sess.inTx
      ∧ res.2.baseDb = sess.baseDb
      ∧ res.2.savepoints = sess.savepoints := by
  induction body with
  | noop =>
    intro sess
    simp [execBodyOnSession]
  | mutate m =>
    intro sess
    simp [execBodyOnSession]
  | fail sig =>
    intro sess
    simp [execBodyOnSession]
  | seq first second ih1 ih2 =>
    intro sess
    unfold execBodyOnSession
    rcases ih1 sess with ⟨hc1, ho1, ht1, hb1, hs1⟩
    cases h1 : execBodyOnSession sess first with
    | mk sig1 sess1 =>
      rw [h1] at hc1 ho1 ht1 hb1 hs1
      cases sig1 with
      | normal =>
        rcases ih2 sess1 with ⟨hc2, ho2, ht2, hb2, hs2⟩
        exact ⟨hc2.trans hc1, ho2.trans ho1, ht2.trans ht1, hb2.trans hb1, hs2.trans hs1⟩
      | raised =>
        exact ⟨hc1, ho1, ht1, hb1, hs1⟩
      | cancelled =>
        exact ⟨hc1, ho1, ht1, hb1, hs1⟩
  | nested savepoint catchRaised inner ih =>
    intro sess
    unfold execBodyOnSession
    cases savepoint with
    | true =>
      simp only [↓reduceIte]
      have hInv := ih (enterSavepoint sess)
      cases hIn : execBodyOnSession (enterSavepoint sess) inner with
      | mk sigInner sessAfter =>
        rw [hIn] at hInv
        rcases hInv with ⟨hc, ho, ht, hb, hsp⟩
        simp only [enterSavepoint] at hc ho ht hb hsp
        have hexit :
            (exitSavepoint sessAfter sigInner).connId = sess.connId
            ∧ (exitSavepoint sessAfter sigInner).ownerTask = sess.ownerTask
            ∧ (exitSavepoint sessAfter sigInner).inTx = sess.inTx
            ∧ (exitSavepoint sessAfter sigInner).baseDb = sess.baseDb
            ∧ (exitSavepoint sessAfter sigInner).savepoints = sess.savepoints := by
          unfold exitSavepoint
          rw [hsp]
          cases sigInner with
          | normal =>
            cases sessAfter.needsRollback <;> simp [hc, ho, ht, hb]
          | raised =>
            simp [hc, ho, ht, hb]
          | cancelled =>
            simp [hc, ho, ht, hb]
        cases sigInner with
        | normal => exact hexit
        | raised =>
          cases catchRaised <;> exact hexit
        | cancelled => exact hexit
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      have hInv := ih sess
      cases hIn : execBodyOnSession sess inner with
      | mk sigInner sessAfter =>
        rw [hIn] at hInv
        rcases hInv with ⟨hc, ho, ht, hb, hsp⟩
        have hexit :
            (exitNoSavepoint sessAfter sigInner).connId = sess.connId
            ∧ (exitNoSavepoint sessAfter sigInner).ownerTask = sess.ownerTask
            ∧ (exitNoSavepoint sessAfter sigInner).inTx = sess.inTx
            ∧ (exitNoSavepoint sessAfter sigInner).baseDb = sess.baseDb
            ∧ (exitNoSavepoint sessAfter sigInner).savepoints = sess.savepoints := by
          cases sigInner <;> exact ⟨hc, ho, ht, hb, hsp⟩
        cases sigInner with
        | normal => exact hexit
        | raised =>
          cases catchRaised <;> exact hexit
        | cancelled => exact hexit

theorem execBodyOnSession_needsRollback_sticky
    (body : TxBody) :
    ∀ (sess : PinnedSession),
      sess.needsRollback = true →
      (execBodyOnSession sess body).2.needsRollback = true := by
  induction body with
  | noop =>
    intro sess h
    simpa [execBodyOnSession] using h
  | mutate m =>
    intro sess h
    simpa [execBodyOnSession] using h
  | fail sig =>
    intro sess h
    simpa [execBodyOnSession] using h
  | seq first second ih1 ih2 =>
    intro sess h
    unfold execBodyOnSession
    have h1 := ih1 sess h
    cases hf : execBodyOnSession sess first with
    | mk sig1 sess1 =>
      rw [hf] at h1
      cases sig1 with
      | normal => exact ih2 sess1 h1
      | raised => exact h1
      | cancelled => exact h1
  | nested savepoint catchRaised inner ih =>
    intro sess h
    unfold execBodyOnSession
    cases savepoint with
    | true =>
      simp only [↓reduceIte]
      have hInv := execBodyOnSession_invariants inner (enterSavepoint sess)
      cases hIn : execBodyOnSession (enterSavepoint sess) inner with
      | mk sigInner sessAfter =>
        rw [hIn] at hInv
        have hsp : sessAfter.savepoints = (enterSavepoint sess).savepoints := hInv.2.2.2.2
        have hexit : (exitSavepoint sessAfter sigInner).needsRollback = true := by
          unfold exitSavepoint
          rw [hsp]
          simp only [enterSavepoint]
          cases sigInner with
          | normal =>
            cases sessAfter.needsRollback <;> simp [h]
          | raised => simp [h]
          | cancelled => simp
        cases sigInner with
        | normal => exact hexit
        | raised =>
          cases catchRaised <;> exact hexit
        | cancelled => exact hexit
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      have h1 := ih sess h
      cases hIn : execBodyOnSession sess inner with
      | mk sigInner sessAfter =>
        rw [hIn] at h1
        have hexit : (exitNoSavepoint sessAfter sigInner).needsRollback = true := by
          cases sigInner with
          | normal => exact h1
          | raised => rfl
          | cancelled => rfl
        cases sigInner with
        | normal => exact hexit
        | raised =>
          cases catchRaised <;> exact hexit
        | cancelled => exact hexit

/-! ### Part 2: Pool Slot Conservation & Capacity Invariants -/

theorem exitTopLevel_all_signals_conserve_active
    (rt : AsyncRuntime)
    (t : TaskId)
    (sess : PinnedSession)
    (preActive : Nat)
    (sig : ExitSignal)
    (transportOk : Bool)
    (hpinned : rt.pinned t = some sess)
    (hact : rt.pool.active = preActive + 1)
    (hcap : rt.pool.active + rt.pool.idle.length ≤ rt.pool.maxSize) :
    let rt' := (exitTopLevel rt t sig transportOk).2
    rt'.pool.active = preActive
    ∧ rt'.pinned t = none
    ∧ rt'.pool.active + rt'.pool.idle.length ≤ rt'.pool.maxSize := by
  unfold exitTopLevel
  rw [hpinned]
  dsimp only
  cases sig with
  | normal =>
    dsimp only
    by_cases hcommit : (!sess.needsRollback && sess.healthy && transportOk) = true
    · simp only [hcommit, ↓reduceIte]
      rcases poolReturn_decrements_active_and_preserves_cap rt.pool sess.connId true hcap with
        ⟨hr1, _, hr3⟩
      refine ⟨?_, updatePinned_self _ _ _, hr3⟩
      omega
    · have hfalse : (!sess.needsRollback && sess.healthy && transportOk) = false := by
        cases h : (!sess.needsRollback && sess.healthy && transportOk) with
        | false => rfl
        | true => exact absurd h hcommit
      simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
      rcases poolReturn_decrements_active_and_preserves_cap
        rt.pool sess.connId (sess.healthy && transportOk) hcap with ⟨hr1, _, hr3⟩
      refine ⟨?_, updatePinned_self _ _ _, hr3⟩
      omega
  | raised =>
    dsimp only
    rcases poolReturn_decrements_active_and_preserves_cap
      rt.pool sess.connId (sess.healthy && transportOk) hcap with ⟨hr1, _, hr3⟩
    refine ⟨?_, updatePinned_self _ _ _, hr3⟩
    omega
  | cancelled =>
    dsimp only
    rcases poolReturn_decrements_active_and_preserves_cap rt.pool sess.connId false hcap with
      ⟨hr1, _, hr3⟩
    refine ⟨?_, updatePinned_self _ _ _, hr3⟩
    omega

theorem aatomic_conserves_pool_active
    (rt : AsyncRuntime)
    (t : TaskId)
    (body : TxBody)
    (transportOk : Bool)
    (hfree : rt.pinned t = none) :
    let res := runAatomic rt t body transportOk
    res.2.pool.active = rt.pool.active
    ∧ res.2.pinned t = none := by
  unfold runAatomic
  rw [hfree]
  cases hent : enterTopLevel rt t with
  | none =>
    simp [hfree]
  | some p =>
    rcases p with ⟨sess0, rtEnt⟩
    unfold enterTopLevel at hent
    rw [hfree] at hent
    cases hco : poolCheckout rt.pool with
    | none =>
      rw [hco] at hent
      cases hent
    | some cp =>
      rcases cp with ⟨cid, pool1⟩
      rw [hco] at hent
      simp only [Option.some.injEq, Prod.mk.injEq] at hent
      rcases hent with ⟨rfl, rfl⟩
      have hact1 : pool1.active = rt.pool.active + 1 := by
        unfold poolCheckout at hco
        by_cases hlt : rt.pool.active < rt.pool.maxSize
        · simp only [hlt, ↓reduceIte] at hco
          cases hidle : rt.pool.idle with
          | nil =>
            rw [hidle] at hco
            simp only [Option.some.injEq, Prod.mk.injEq] at hco
            rcases hco with ⟨_, rfl⟩
            rfl
          | cons c rest =>
            rw [hidle] at hco
            simp only [Option.some.injEq, Prod.mk.injEq] at hco
            rcases hco with ⟨_, rfl⟩
            rfl
        · simp only [hlt, ↓reduceIte] at hco
          cases hco
      simp only [runBodyInRuntime, updatePinned_self]
      cases hbody : execBodyOnSession _ body with
      | mk sig sess1 =>
        simp only [exitTopLevel, updatePinned_self]
        cases sig with
        | normal =>
          by_cases hcommit : (!sess1.needsRollback && sess1.healthy && transportOk) = true
          · simp only [hcommit, ↓reduceIte, poolReturn, hact1, Nat.add_sub_cancel]
            split <;> exact ⟨rfl, updatePinned_self _ _ _⟩
          · have hfalse : (!sess1.needsRollback && sess1.healthy && transportOk) = false := by
              cases h : (!sess1.needsRollback && sess1.healthy && transportOk) with
              | false => rfl
              | true => exact absurd h hcommit
            simp only [hfalse, Bool.false_eq_true, ↓reduceIte, poolReturn, hact1, Nat.add_sub_cancel]
            split <;> exact ⟨rfl, updatePinned_self _ _ _⟩
        | raised =>
          simp only [poolReturn, hact1, Nat.add_sub_cancel]
          split <;> exact ⟨rfl, updatePinned_self _ _ _⟩
        | cancelled =>
          simp only [poolReturn, hact1, Nat.add_sub_cancel, Bool.false_and, Bool.false_eq_true,
            ↓reduceIte]
          exact ⟨trivial, updatePinned_self _ _ _⟩

theorem aatomic_preserves_pool_capacity
    (rt : AsyncRuntime)
    (t : TaskId)
    (body : TxBody)
    (transportOk : Bool)
    (hfree : rt.pinned t = none)
    (hcap : rt.pool.active + rt.pool.idle.length ≤ rt.pool.maxSize) :
    let rt' := (runAatomic rt t body transportOk).2
    rt'.pool.active + rt'.pool.idle.length ≤ rt'.pool.maxSize
    ∧ rt'.pool.maxSize = rt.pool.maxSize := by
  unfold runAatomic
  rw [hfree]
  cases hent : enterTopLevel rt t with
  | none =>
    exact ⟨hcap, rfl⟩
  | some p =>
    rcases p with ⟨sess0, rtEnt⟩
    unfold enterTopLevel at hent
    rw [hfree] at hent
    cases hco : poolCheckout rt.pool with
    | none =>
      rw [hco] at hent
      cases hent
    | some cp =>
      rcases cp with ⟨cid, pool1⟩
      rw [hco] at hent
      simp only [Option.some.injEq, Prod.mk.injEq] at hent
      rcases hent with ⟨rfl, rfl⟩
      rcases poolCheckout_increments_active_and_preserves_cap rt.pool pool1 cid hcap hco with
        ⟨_, hmax1, hcap1⟩
      simp only [runBodyInRuntime, updatePinned_self]
      cases hbody : execBodyOnSession _ body with
      | mk sig sess1 =>
        simp only [exitTopLevel, updatePinned_self]
        cases sig with
        | normal =>
          by_cases hcommit : (!sess1.needsRollback && sess1.healthy && transportOk) = true
          · simp only [hcommit, ↓reduceIte]
            have hr := poolReturn_decrements_active_and_preserves_cap pool1 sess1.connId true hcap1
            exact ⟨hr.2.2, hr.2.1.trans hmax1⟩
          · have hfalse : (!sess1.needsRollback && sess1.healthy && transportOk) = false := by
              cases h : (!sess1.needsRollback && sess1.healthy && transportOk) with
              | false => rfl
              | true => exact absurd h hcommit
            simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
            have hr := poolReturn_decrements_active_and_preserves_cap
              pool1 sess1.connId (sess1.healthy && transportOk) hcap1
            exact ⟨hr.2.2, hr.2.1.trans hmax1⟩
        | raised =>
          have hr := poolReturn_decrements_active_and_preserves_cap
            pool1 sess1.connId (sess1.healthy && transportOk) hcap1
          exact ⟨hr.2.2, hr.2.1.trans hmax1⟩
        | cancelled =>
          have hr := poolReturn_decrements_active_and_preserves_cap pool1 sess1.connId false hcap1
          exact ⟨hr.2.2, hr.2.1.trans hmax1⟩

theorem aatomic_cancelled_discards_conn_never_returns_to_idle
    (rt : AsyncRuntime)
    (t : TaskId)
    (body : TxBody)
    (transportOk : Bool)
    (hfree : rt.pinned t = none)
    (hroom : rt.pool.active < rt.pool.maxSize)
    (hcancel : ∀ s, (execBodyOnSession s body).1 = .cancelled) :
    let res := runAatomic rt t body transportOk
    res.1 = .rolledBack .cancelled true
    ∧ res.2.committedDb = rt.committedDb
    ∧ res.2.pool.active = rt.pool.active
    ∧ res.2.pool.discarded = rt.pool.discarded + 1
    ∧ res.2.pinned t = none := by
  unfold runAatomic
  rw [hfree]
  unfold enterTopLevel
  rw [hfree]
  unfold poolCheckout
  simp only [hroom, ↓reduceIte]
  cases hidle : rt.pool.idle with
  | nil =>
    simp only [runBodyInRuntime, updatePinned_self]
    have hc := hcancel
      { connId := rt.pool.nextConnId
        ownerTask := t
        inTx := true
        needsRollback := false
        healthy := true
        baseDb := rt.committedDb
        workingDb := rt.committedDb
        savepoints := []
        nextSpId := 1
        wireCmds := [.beginTx] }
    cases hbody : execBodyOnSession _ body with
    | mk sig sess1 =>
      rw [hbody] at hc
      subst hc
      simp [exitTopLevel, poolReturn, updatePinned_self]
  | cons cid rest =>
    simp only [runBodyInRuntime, updatePinned_self]
    have hc := hcancel
      { connId := cid
        ownerTask := t
        inTx := true
        needsRollback := false
        healthy := true
        baseDb := rt.committedDb
        workingDb := rt.committedDb
        savepoints := []
        nextSpId := 1
        wireCmds := [.beginTx] }
    cases hbody : execBodyOnSession _ body with
    | mk sig sess1 =>
      rw [hbody] at hc
      subst hc
      simp [exitTopLevel, poolReturn, updatePinned_self]

/-! ### Part 3: Nested Savepoint Isolation & `savepoint=False` Propagation -/

theorem nested_savepoint_exception_isolates_mutations
    (sess : PinnedSession)
    (inner : TxBody)
    (hinTx : sess.inTx = true)
    (hhealthy : sess.needsRollback = false)
    (hraise : (execBodyOnSession (enterSavepoint sess) inner).1 = .raised) :
    let res := execBodyOnSession sess (.nested true true inner)
    res.1 = .normal
    ∧ res.2.workingDb = sess.workingDb
    ∧ res.2.inTx = true
    ∧ res.2.needsRollback = false
    ∧ res.2.savepoints = sess.savepoints := by
  unfold execBodyOnSession
  simp only [↓reduceIte]
  have hInv := execBodyOnSession_invariants inner (enterSavepoint sess)
  cases hIn : execBodyOnSession (enterSavepoint sess) inner with
  | mk sigInner sessAfter =>
    rw [hIn] at hraise hInv
    subst hraise
    rcases hInv with ⟨_, _, ht, _, hsp⟩
    simp only [enterSavepoint] at ht hsp
    unfold exitSavepoint
    rw [hsp]
    simp [hinTx, hhealthy, ht]

theorem nested_savepoint_normal_preserves_inner_and_outer_mutations
    (sess : PinnedSession)
    (mInner : Mutation)
    (hinTx : sess.inTx = true)
    (hhealthy : sess.needsRollback = false) :
    let res := execBodyOnSession sess (.nested true true (.mutate mInner))
    res.1 = .normal
    ∧ res.2.workingDb = sess.workingDb ++ [mInner]
    ∧ res.2.inTx = true
    ∧ res.2.needsRollback = false
    ∧ res.2.savepoints = sess.savepoints := by
  simp [execBodyOnSession, enterSavepoint, exitSavepoint, hinTx, hhealthy]

theorem outer_aatomic_commits_after_caught_savepoint_rollback
    (rt : AsyncRuntime)
    (t : TaskId)
    (mOuter mInnerBad mOuterAfter : Mutation)
    (hfree : rt.pinned t = none)
    (hroom : rt.pool.active < rt.pool.maxSize) :
    let body : TxBody :=
      .seq (.mutate mOuter)
        (.seq (.nested true true (.seq (.mutate mInnerBad) (.fail .raised)))
              (.mutate mOuterAfter))
    let res := runAatomic rt t body true
    res.1 = .committed (rt.committedDb ++ [mOuter, mOuterAfter])
    ∧ res.2.committedDb = rt.committedDb ++ [mOuter, mOuterAfter]
    ∧ res.2.pool.active = rt.pool.active := by
  unfold runAatomic
  rw [hfree]
  unfold enterTopLevel
  rw [hfree]
  unfold poolCheckout
  simp only [hroom, ↓reduceIte]
  cases hidle : rt.pool.idle with
  | nil =>
    simp only [runBodyInRuntime, updatePinned_self, execBodyOnSession, enterSavepoint,
      exitSavepoint, exitTopLevel, Bool.not_false, Bool.and_self, ↓reduceIte, poolReturn,
      Nat.add_sub_cancel, List.append_assoc, List.cons_append, List.nil_append]
    split <;> simp
  | cons cid rest =>
    simp only [runBodyInRuntime, updatePinned_self, execBodyOnSession, enterSavepoint,
      exitSavepoint, exitTopLevel, Bool.not_false, Bool.and_self, ↓reduceIte, poolReturn,
      Nat.add_sub_cancel, List.append_assoc, List.cons_append, List.nil_append]
    split <;> simp

theorem nested_no_savepoint_exception_marks_outer_rollback
    (sess : PinnedSession)
    (inner : TxBody)
    (catchRaised : Bool)
    (hraise : (execBodyOnSession sess inner).1 = .raised) :
    let res := execBodyOnSession sess (.nested false catchRaised inner)
    res.2.needsRollback = true
    ∧ res.2.savepoints = sess.savepoints := by
  unfold execBodyOnSession
  simp only [Bool.false_eq_true, ↓reduceIte]
  have hInv := execBodyOnSession_invariants inner sess
  cases hIn : execBodyOnSession sess inner with
  | mk sigInner sessAfter =>
    rw [hIn] at hraise hInv
    subst hraise
    cases catchRaised <;> exact ⟨rfl, hInv.2.2.2.2⟩

theorem nested_no_savepoint_caught_exception_aborts_outer_commit
    (rt : AsyncRuntime)
    (t : TaskId)
    (mOuter mInner : Mutation)
    (afterBody : TxBody)
    (hfree : rt.pinned t = none)
    (hroom : rt.pool.active < rt.pool.maxSize) :
    let body : TxBody :=
      .seq (.mutate mOuter)
        (.seq (.nested false true (.seq (.mutate mInner) (.fail .raised)))
              afterBody)
    let res := runAatomic rt t body true
    res.2.committedDb = rt.committedDb
    ∧ res.2.pool.active = rt.pool.active := by
  have hconserve := aatomic_conserves_pool_active rt t
    (.seq (.mutate mOuter)
      (.seq (.nested false true (.seq (.mutate mInner) (.fail .raised))) afterBody))
    true hfree
  refine ⟨?_, hconserve.1⟩
  unfold runAatomic
  rw [hfree]
  unfold enterTopLevel
  rw [hfree]
  unfold poolCheckout
  simp only [hroom, ↓reduceIte]
  cases hidle : rt.pool.idle with
  | nil =>
    simp only [runBodyInRuntime, updatePinned_self]
    have hsticky :
        (execBodyOnSession
          { connId := rt.pool.nextConnId
            ownerTask := t
            inTx := true
            needsRollback := false
            healthy := true
            baseDb := rt.committedDb
            workingDb := rt.committedDb
            savepoints := []
            nextSpId := 1
            wireCmds := [.beginTx] }
          (.seq (.mutate mOuter)
            (.seq (.nested false true (.seq (.mutate mInner) (.fail .raised))) afterBody))).2.needsRollback = true := by
      simp only [execBodyOnSession, Bool.false_eq_true, ↓reduceIte, exitNoSavepoint]
      exact execBodyOnSession_needsRollback_sticky afterBody _ rfl
    cases hbody : execBodyOnSession _ _ with
    | mk sig sess1 =>
      rw [hbody] at hsticky
      dsimp only at hsticky
      cases sig with
      | normal => simp [exitTopLevel, updatePinned_self, hsticky]
      | raised => simp [exitTopLevel, updatePinned_self]
      | cancelled => simp [exitTopLevel, updatePinned_self]
  | cons cid rest =>
    simp only [runBodyInRuntime, updatePinned_self]
    have hsticky :
        (execBodyOnSession
          { connId := cid
            ownerTask := t
            inTx := true
            needsRollback := false
            healthy := true
            baseDb := rt.committedDb
            workingDb := rt.committedDb
            savepoints := []
            nextSpId := 1
            wireCmds := [.beginTx] }
          (.seq (.mutate mOuter)
            (.seq (.nested false true (.seq (.mutate mInner) (.fail .raised))) afterBody))).2.needsRollback = true := by
      simp only [execBodyOnSession, Bool.false_eq_true, ↓reduceIte, exitNoSavepoint]
      exact execBodyOnSession_needsRollback_sticky afterBody _ rfl
    cases hbody : execBodyOnSession _ _ with
    | mk sig sess1 =>
      rw [hbody] at hsticky
      dsimp only at hsticky
      cases sig with
      | normal => simp [exitTopLevel, updatePinned_self, hsticky]
      | raised => simp [exitTopLevel, updatePinned_self]
      | cancelled => simp [exitTopLevel, updatePinned_self]

theorem cancelled_never_caught_and_aborts_outer
    (rt : AsyncRuntime)
    (t : TaskId)
    (savepoint catchRaised : Bool)
    (mOuter mInner : Mutation)
    (afterBody : TxBody)
    (hfree : rt.pinned t = none)
    (hroom : rt.pool.active < rt.pool.maxSize) :
    let body : TxBody :=
      .seq (.mutate mOuter)
        (.seq (.nested savepoint catchRaised (.seq (.mutate mInner) (.fail .cancelled)))
              afterBody)
    let res := runAatomic rt t body true
    res.1 = .rolledBack .cancelled true
    ∧ res.2.committedDb = rt.committedDb
    ∧ res.2.pool.active = rt.pool.active
    ∧ res.2.pool.discarded = rt.pool.discarded + 1 := by
  have hcancel :
      ∀ s,
        (execBodyOnSession s
          (.seq (.mutate mOuter)
            (.seq (.nested savepoint catchRaised (.seq (.mutate mInner) (.fail .cancelled)))
                  afterBody))).1 = .cancelled := by
    intro s
    cases savepoint <;> simp [execBodyOnSession, enterSavepoint, exitSavepoint, exitNoSavepoint]
  have hres := aatomic_cancelled_discards_conn_never_returns_to_idle rt t
    (.seq (.mutate mOuter)
      (.seq (.nested savepoint catchRaised (.seq (.mutate mInner) (.fail .cancelled)))
            afterBody))
    true hfree hroom hcancel
  exact ⟨hres.1, hres.2.1, hres.2.2.1, hres.2.2.2.1⟩

/-! ### Part 4: Concurrent Task Isolation -/

theorem aatomic_enter_preserves_other_task_session
    (rt rt' : AsyncRuntime)
    (t1 t2 : TaskId)
    (sess1 : PinnedSession)
    (hne : t1 ≠ t2)
    (hent : enterTopLevel rt t1 = some (sess1, rt')) :
    rt'.pinned t2 = rt.pinned t2 := by
  unfold enterTopLevel at hent
  cases hp : rt.pinned t1 with
  | some _ =>
    rw [hp] at hent
    cases hent
  | none =>
    rw [hp] at hent
    cases hco : poolCheckout rt.pool with
    | none =>
      rw [hco] at hent
      cases hent
    | some cp =>
      rcases cp with ⟨cid, pool'⟩
      rw [hco] at hent
      simp only [Option.some.injEq, Prod.mk.injEq] at hent
      rcases hent with ⟨_, rfl⟩
      exact updatePinned_other rt.pinned t1 t2 _ (Ne.symm hne)

theorem aatomic_full_run_preserves_other_task_session
    (rt : AsyncRuntime)
    (t1 t2 : TaskId)
    (body : TxBody)
    (transportOk : Bool)
    (hne : t1 ≠ t2) :
    (runAatomic rt t1 body transportOk).2.pinned t2 = rt.pinned t2 := by
  unfold runAatomic
  cases hp : rt.pinned t1 with
  | some _ => rfl
  | none =>
    cases hent : enterTopLevel rt t1 with
    | none => rfl
    | some p =>
      rcases p with ⟨sess0, rtEnt⟩
      dsimp only
      have hother1 : rtEnt.pinned t2 = rt.pinned t2 :=
        aatomic_enter_preserves_other_task_session rt rtEnt t1 t2 sess0 hne hent
      cases hrun : runBodyInRuntime rtEnt t1 body with
      | none => exact hother1
      | some p2 =>
        rcases p2 with ⟨sig, rtAfter⟩
        dsimp only
        have hother2 : rtAfter.pinned t2 = rtEnt.pinned t2 := by
          unfold runBodyInRuntime at hrun
          cases hp1 : rtEnt.pinned t1 with
          | none =>
            rw [hp1] at hrun
            cases hrun
          | some s =>
            rw [hp1] at hrun
            simp only [Option.some.injEq, Prod.mk.injEq] at hrun
            rcases hrun with ⟨_, rfl⟩
            exact updatePinned_other rtEnt.pinned t1 t2 _ (Ne.symm hne)
        have hother3 : (exitTopLevel rtAfter t1 sig transportOk).2.pinned t2 = rtAfter.pinned t2 := by
          unfold exitTopLevel
          cases hp2 : rtAfter.pinned t1 with
          | none => rfl
          | some s =>
            cases sig with
            | normal =>
              by_cases hcommit : (!s.needsRollback && s.healthy && transportOk) = true
              · simp only [hcommit, ↓reduceIte]
                exact updatePinned_other rtAfter.pinned t1 t2 none (Ne.symm hne)
              · have hfalse : (!s.needsRollback && s.healthy && transportOk) = false := by
                  cases h : (!s.needsRollback && s.healthy && transportOk) with
                  | false => rfl
                  | true => exact absurd h hcommit
                simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
                exact updatePinned_other rtAfter.pinned t1 t2 none (Ne.symm hne)
            | raised =>
              exact updatePinned_other rtAfter.pinned t1 t2 none (Ne.symm hne)
            | cancelled =>
              exact updatePinned_other rtAfter.pinned t1 t2 none (Ne.symm hne)
        exact hother3.trans (hother2.trans hother1)

theorem enterTopLevel_preserves_unique_ids
    (rt rt' : AsyncRuntime)
    (t : TaskId)
    (sess : PinnedSession)
    (huniq : PoolUniqueIds rt)
    (hent : enterTopLevel rt t = some (sess, rt')) :
    PoolUniqueIds rt' := by
  unfold enterTopLevel at hent
  cases hp : rt.pinned t with
  | some _ =>
    rw [hp] at hent
    cases hent
  | none =>
    rw [hp] at hent
    unfold poolCheckout at hent
    by_cases hlt : rt.pool.active < rt.pool.maxSize
    · simp only [hlt, ↓reduceIte] at hent
      cases hidle : rt.pool.idle with
      | nil =>
        rw [hidle] at hent
        simp only [Option.some.injEq, Prod.mk.injEq] at hent
        rcases hent with ⟨rfl, rfl⟩
        refine ⟨by simp, ?_, ?_, ?_, ?_⟩
        · intro c hc
          cases hc
        · intro tx sx hx
          dsimp only at hx ⊢
          by_cases htx : tx = t
          · subst htx
            rw [updatePinned_self] at hx
            simp only [Option.some.injEq] at hx
            subst hx
            simp
          · rw [updatePinned_other _ _ _ _ htx] at hx
            exact Nat.lt_succ_of_lt (huniq.pinnedLtNext tx sx hx)
        · intro tx sx _
          simp
        · intro t1 t2 s1 s2 hne h1 h2
          dsimp only at h1 h2
          by_cases ht1 : t1 = t
          · subst ht1
            have ht2 : t2 ≠ t1 := Ne.symm hne
            rw [updatePinned_self] at h1
            rw [updatePinned_other _ _ _ _ ht2] at h2
            simp only [Option.some.injEq] at h1
            subst h1
            exact Nat.ne_of_gt (huniq.pinnedLtNext t2 s2 h2)
          · by_cases ht2 : t2 = t
            · subst ht2
              rw [updatePinned_other _ _ _ _ ht1] at h1
              rw [updatePinned_self] at h2
              simp only [Option.some.injEq] at h2
              subst h2
              exact Nat.ne_of_lt (huniq.pinnedLtNext t1 s1 h1)
            · rw [updatePinned_other _ _ _ _ ht1] at h1
              rw [updatePinned_other _ _ _ _ ht2] at h2
              exact huniq.distinctTasksDistinctConns t1 t2 s1 s2 hne h1 h2
      | cons cid rest =>
        rw [hidle] at hent
        simp only [Option.some.injEq, Prod.mk.injEq] at hent
        rcases hent with ⟨rfl, rfl⟩
        have hnd : (cid :: rest).Nodup := by simpa [hidle] using huniq.idleNodup
        rcases List.nodup_cons.mp hnd with ⟨hcid_not_rest, hrest_nd⟩
        have hcid_lt : cid < rt.pool.nextConnId :=
          huniq.idleLtNext cid (by rw [hidle]; exact List.Mem.head _)
        refine ⟨hrest_nd, ?_, ?_, ?_, ?_⟩
        · intro c hc
          dsimp only at hc ⊢
          exact huniq.idleLtNext c (by rw [hidle]; exact List.Mem.tail _ hc)
        · intro tx sx hx
          dsimp only at hx ⊢
          by_cases htx : tx = t
          · subst htx
            rw [updatePinned_self] at hx
            simp only [Option.some.injEq] at hx
            subst hx
            exact hcid_lt
          · rw [updatePinned_other _ _ _ _ htx] at hx
            exact huniq.pinnedLtNext tx sx hx
        · intro tx sx hx
          dsimp only at hx ⊢
          by_cases htx : tx = t
          · subst htx
            rw [updatePinned_self] at hx
            simp only [Option.some.injEq] at hx
            subst hx
            exact hcid_not_rest
          · rw [updatePinned_other _ _ _ _ htx] at hx
            have hnot := huniq.pinnedNotIdle tx sx hx
            rw [hidle] at hnot
            intro hmem
            exact hnot (List.Mem.tail _ hmem)
        · intro t1 t2 s1 s2 hne h1 h2
          dsimp only at h1 h2
          by_cases ht1 : t1 = t
          · subst ht1
            have ht2 : t2 ≠ t1 := Ne.symm hne
            rw [updatePinned_self] at h1
            rw [updatePinned_other _ _ _ _ ht2] at h2
            simp only [Option.some.injEq] at h1
            subst h1
            have hnot2 := huniq.pinnedNotIdle t2 s2 h2
            rw [hidle] at hnot2
            intro heq
            exact hnot2 (heq ▸ List.Mem.head _)
          · by_cases ht2 : t2 = t
            · subst ht2
              rw [updatePinned_other _ _ _ _ ht1] at h1
              rw [updatePinned_self] at h2
              simp only [Option.some.injEq] at h2
              subst h2
              have hnot1 := huniq.pinnedNotIdle t1 s1 h1
              rw [hidle] at hnot1
              intro heq
              exact hnot1 (heq.symm ▸ List.Mem.head _)
            · rw [updatePinned_other _ _ _ _ ht1] at h1
              rw [updatePinned_other _ _ _ _ ht2] at h2
              exact huniq.distinctTasksDistinctConns t1 t2 s1 s2 hne h1 h2
    · simp only [hlt, ↓reduceIte] at hent
      cases hent

theorem runBodyInRuntime_preserves_unique_ids
    (rt rt' : AsyncRuntime)
    (t : TaskId)
    (body : TxBody)
    (sig : ExitSignal)
    (huniq : PoolUniqueIds rt)
    (hrun : runBodyInRuntime rt t body = some (sig, rt')) :
    PoolUniqueIds rt' := by
  unfold runBodyInRuntime at hrun
  cases hp : rt.pinned t with
  | none =>
    rw [hp] at hrun
    cases hrun
  | some sess =>
    rw [hp] at hrun
    dsimp only at hrun
    have hInv := execBodyOnSession_invariants body sess
    cases hbody : execBodyOnSession sess body with
    | mk sig0 sess' =>
      rw [hbody] at hrun hInv
      simp only [Option.some.injEq, Prod.mk.injEq] at hrun
      rcases hrun with ⟨_, rfl⟩
      have hcid : sess'.connId = sess.connId := hInv.1
      refine ⟨huniq.idleNodup, huniq.idleLtNext, ?_, ?_, ?_⟩
      · intro tx sx hx
        dsimp only at hx ⊢
        by_cases htx : tx = t
        · subst htx
          rw [updatePinned_self] at hx
          simp only [Option.some.injEq] at hx
          subst hx
          rw [hcid]
          exact huniq.pinnedLtNext tx sess hp
        · rw [updatePinned_other _ _ _ _ htx] at hx
          exact huniq.pinnedLtNext tx sx hx
      · intro tx sx hx
        dsimp only at hx ⊢
        by_cases htx : tx = t
        · subst htx
          rw [updatePinned_self] at hx
          simp only [Option.some.injEq] at hx
          subst hx
          rw [hcid]
          exact huniq.pinnedNotIdle tx sess hp
        · rw [updatePinned_other _ _ _ _ htx] at hx
          exact huniq.pinnedNotIdle tx sx hx
      · intro t1 t2 s1 s2 hne h1 h2
        dsimp only at h1 h2
        by_cases ht1 : t1 = t
        · subst ht1
          have ht2 : t2 ≠ t1 := Ne.symm hne
          rw [updatePinned_self] at h1
          rw [updatePinned_other _ _ _ _ ht2] at h2
          simp only [Option.some.injEq] at h1
          subst h1
          rw [hcid]
          exact huniq.distinctTasksDistinctConns t1 t2 sess s2 hne hp h2
        · by_cases ht2 : t2 = t
          · subst ht2
            rw [updatePinned_other _ _ _ _ ht1] at h1
            rw [updatePinned_self] at h2
            simp only [Option.some.injEq] at h2
            subst h2
            rw [hcid]
            exact huniq.distinctTasksDistinctConns t1 t2 s1 sess hne h1 hp
          · rw [updatePinned_other _ _ _ _ ht1] at h1
            rw [updatePinned_other _ _ _ _ ht2] at h2
            exact huniq.distinctTasksDistinctConns t1 t2 s1 s2 hne h1 h2

private theorem poolReturn_preserves_unique_ids
    (rt : AsyncRuntime)
    (t : TaskId)
    (sess : PinnedSession)
    (reusable : Bool)
    (nextDb : List Mutation)
    (huniq : PoolUniqueIds rt)
    (hp : rt.pinned t = some sess) :
    PoolUniqueIds
      { pool := poolReturn rt.pool sess.connId reusable
        committedDb := nextDb
        pinned := updatePinned rt.pinned t none } := by
  unfold poolReturn
  by_cases hcond : (reusable && decide (rt.pool.active - 1 + rt.pool.idle.length < rt.pool.maxSize)) = true
  · simp only [hcond, ↓reduceIte]
    have hcid_lt : sess.connId < rt.pool.nextConnId := huniq.pinnedLtNext t sess hp
    have hcid_not_idle : sess.connId ∉ rt.pool.idle := huniq.pinnedNotIdle t sess hp
    refine ⟨List.nodup_cons.mpr ⟨hcid_not_idle, huniq.idleNodup⟩, ?_, ?_, ?_, ?_⟩
    · intro c hc
      dsimp only at hc ⊢
      cases hc with
      | head => exact hcid_lt
      | tail _ htl => exact huniq.idleLtNext c htl
    · intro tx sx hx
      dsimp only at hx ⊢
      by_cases htx : tx = t
      · subst htx
        rw [updatePinned_self] at hx
        cases hx
      · rw [updatePinned_other _ _ _ _ htx] at hx
        exact huniq.pinnedLtNext tx sx hx
    · intro tx sx hx
      dsimp only at hx ⊢
      by_cases htx : tx = t
      · subst htx
        rw [updatePinned_self] at hx
        cases hx
      · rw [updatePinned_other _ _ _ _ htx] at hx
        intro hmem
        rcases List.mem_cons.mp hmem with heq | htl
        · exact huniq.distinctTasksDistinctConns tx t sx sess htx hx hp heq
        · exact huniq.pinnedNotIdle tx sx hx htl
    · intro t1 t2 s1 s2 hne h1 h2
      dsimp only at h1 h2
      by_cases ht1 : t1 = t
      · subst ht1
        rw [updatePinned_self] at h1
        cases h1
      · by_cases ht2 : t2 = t
        · subst ht2
          rw [updatePinned_self] at h2
          cases h2
        · rw [updatePinned_other _ _ _ _ ht1] at h1
          rw [updatePinned_other _ _ _ _ ht2] at h2
          exact huniq.distinctTasksDistinctConns t1 t2 s1 s2 hne h1 h2
  · have hfalse : (reusable && decide (rt.pool.active - 1 + rt.pool.idle.length < rt.pool.maxSize)) = false := by
      cases h : (reusable && decide (rt.pool.active - 1 + rt.pool.idle.length < rt.pool.maxSize)) with
      | false => rfl
      | true => exact absurd h hcond
    simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
    refine ⟨huniq.idleNodup, huniq.idleLtNext, ?_, ?_, ?_⟩
    · intro tx sx hx
      dsimp only at hx ⊢
      by_cases htx : tx = t
      · subst htx
        rw [updatePinned_self] at hx
        cases hx
      · rw [updatePinned_other _ _ _ _ htx] at hx
        exact huniq.pinnedLtNext tx sx hx
    · intro tx sx hx
      dsimp only at hx ⊢
      by_cases htx : tx = t
      · subst htx
        rw [updatePinned_self] at hx
        cases hx
      · rw [updatePinned_other _ _ _ _ htx] at hx
        exact huniq.pinnedNotIdle tx sx hx
    · intro t1 t2 s1 s2 hne h1 h2
      dsimp only at h1 h2
      by_cases ht1 : t1 = t
      · subst ht1
        rw [updatePinned_self] at h1
        cases h1
      · by_cases ht2 : t2 = t
        · subst ht2
          rw [updatePinned_self] at h2
          cases h2
        · rw [updatePinned_other _ _ _ _ ht1] at h1
          rw [updatePinned_other _ _ _ _ ht2] at h2
          exact huniq.distinctTasksDistinctConns t1 t2 s1 s2 hne h1 h2

theorem exitTopLevel_preserves_unique_ids
    (rt : AsyncRuntime)
    (t : TaskId)
    (sig : ExitSignal)
    (transportOk : Bool)
    (huniq : PoolUniqueIds rt) :
    PoolUniqueIds (exitTopLevel rt t sig transportOk).2 := by
  unfold exitTopLevel
  cases hp : rt.pinned t with
  | none => exact huniq
  | some sess =>
    cases sig with
    | normal =>
      by_cases hcommit : (!sess.needsRollback && sess.healthy && transportOk) = true
      · simp only [hcommit, ↓reduceIte]
        exact poolReturn_preserves_unique_ids rt t sess true sess.workingDb huniq hp
      · have hfalse : (!sess.needsRollback && sess.healthy && transportOk) = false := by
          cases h : (!sess.needsRollback && sess.healthy && transportOk) with
          | false => rfl
          | true => exact absurd h hcommit
        simp only [hfalse, Bool.false_eq_true, ↓reduceIte]
        exact poolReturn_preserves_unique_ids rt t sess (sess.healthy && transportOk) rt.committedDb huniq hp
    | raised =>
      exact poolReturn_preserves_unique_ids rt t sess (sess.healthy && transportOk) rt.committedDb huniq hp
    | cancelled =>
      exact poolReturn_preserves_unique_ids rt t sess false rt.committedDb huniq hp

theorem concurrent_tasks_never_share_pinned_session
    (rt0 rt1 rt2 : AsyncRuntime)
    (t1 t2 : TaskId)
    (s1 s2 : PinnedSession)
    (hne : t1 ≠ t2)
    (huniq : PoolUniqueIds rt0)
    (hent1 : enterTopLevel rt0 t1 = some (s1, rt1))
    (hent2 : enterTopLevel rt1 t2 = some (s2, rt2)) :
    rt2.pinned t1 = some s1
    ∧ rt2.pinned t2 = some s2
    ∧ s1.connId ≠ s2.connId
    ∧ s1 ≠ s2 := by
  have huniq1 : PoolUniqueIds rt1 := enterTopLevel_preserves_unique_ids rt0 rt1 t1 s1 huniq hent1
  have huniq2 : PoolUniqueIds rt2 := enterTopLevel_preserves_unique_ids rt1 rt2 t2 s2 huniq1 hent2
  have hp1_in_rt1 : rt1.pinned t1 = some s1 := by
    unfold enterTopLevel at hent1
    cases h0 : rt0.pinned t1 with
    | some _ =>
      rw [h0] at hent1
      cases hent1
    | none =>
      rw [h0] at hent1
      cases hco : poolCheckout rt0.pool with
      | none =>
        rw [hco] at hent1
        cases hent1
      | some cp =>
        rcases cp with ⟨cid, pool'⟩
        rw [hco] at hent1
        simp only [Option.some.injEq, Prod.mk.injEq] at hent1
        rcases hent1 with ⟨rfl, rfl⟩
        exact updatePinned_self _ _ _
  have hp1_in_rt2 : rt2.pinned t1 = some s1 :=
    (aatomic_enter_preserves_other_task_session rt1 rt2 t2 t1 s2 (Ne.symm hne) hent2).trans hp1_in_rt1
  have hp2_in_rt2 : rt2.pinned t2 = some s2 := by
    unfold enterTopLevel at hent2
    cases h0 : rt1.pinned t2 with
    | some _ =>
      rw [h0] at hent2
      cases hent2
    | none =>
      rw [h0] at hent2
      cases hco : poolCheckout rt1.pool with
      | none =>
        rw [hco] at hent2
        cases hent2
      | some cp =>
        rcases cp with ⟨cid, pool'⟩
        rw [hco] at hent2
        simp only [Option.some.injEq, Prod.mk.injEq] at hent2
        rcases hent2 with ⟨rfl, rfl⟩
        exact updatePinned_self _ _ _
  have hdiffCid : s1.connId ≠ s2.connId :=
    huniq2.distinctTasksDistinctConns t1 t2 s1 s2 hne hp1_in_rt2 hp2_in_rt2
  refine ⟨hp1_in_rt2, hp2_in_rt2, hdiffCid, ?_⟩
  intro heq
  exact hdiffCid (congrArg PinnedSession.connId heq)

/-! ### Part 5: `select_for_update` Soundness -/

theorem select_for_update_in_aatomic_uses_pinned_session
    (ctx : SelectForUpdateContext)
    (hsup : ctx.supportsForUpdate = true)
    (haat : ctx.inAatomic = true) :
    routeSelectForUpdate ctx = .pinnedAatomicSession := by
  simp [routeSelectForUpdate, hsup, haat]

theorem select_for_update_in_sync_atomic_stochelo_pg_uses_async_pg_client
    (ctx : SelectForUpdateContext)
    (hsup : ctx.supportsForUpdate = true)
    (hnoAat : ctx.inAatomic = false)
    (hsync : ctx.inSyncAtomic = true)
    (hpg : ctx.backend = .stocheloPostgresql) :
    routeSelectForUpdate ctx = .syncTxAsyncPgClient := by
  simp [routeSelectForUpdate, hsup, hnoAat, hsync, hpg]

theorem select_for_update_in_sync_atomic_foreign_delegates
    (ctx : SelectForUpdateContext)
    (hsup : ctx.supportsForUpdate = true)
    (hnoAat : ctx.inAatomic = false)
    (hsync : ctx.inSyncAtomic = true)
    (hfor : ctx.backend = .foreignBackend) :
    routeSelectForUpdate ctx = .delegateForeignAtomic := by
  simp [routeSelectForUpdate, hsup, hnoAat, hsync, hfor]

theorem select_for_update_outside_tx_rejects
    (ctx : SelectForUpdateContext)
    (hsup : ctx.supportsForUpdate = true)
    (hnoAat : ctx.inAatomic = false)
    (hnoSync : ctx.inSyncAtomic = false) :
    routeSelectForUpdate ctx = .rejectTransactionManagementError := by
  simp [routeSelectForUpdate, hsup, hnoAat, hnoSync]

theorem select_for_update_never_uses_autocommit_pool
    (ctx : SelectForUpdateContext) :
    routeSelectForUpdate ctx ≠ .autocommitPoolSession := by
  unfold routeSelectForUpdate
  cases ctx.supportsForUpdate <;>
    cases ctx.inAatomic <;>
    cases ctx.inSyncAtomic <;>
    cases ctx.backend <;>
    simp

theorem runtime_select_for_update_pinned_and_unpinned
    (rt : AsyncRuntime)
    (t : TaskId)
    (backend : BackendKind) :
    (∀ s, rt.pinned t = some s →
      runtimeSelectForUpdateRoute rt t true false backend = .pinnedAatomicSession)
    ∧ (rt.pinned t = none →
      runtimeSelectForUpdateRoute rt t true false backend = .rejectTransactionManagementError)
    ∧ (∀ inSync,
      runtimeSelectForUpdateRoute rt t true inSync backend ≠ .autocommitPoolSession) := by
  refine ⟨?_, ?_, ?_⟩
  · intro s hs
    simp [runtimeSelectForUpdateRoute, routeSelectForUpdate, hs]
  · intro hnone
    simp [runtimeSelectForUpdateRoute, routeSelectForUpdate, hnone]
  · intro inSync
    exact select_for_update_never_uses_autocommit_pool _

/-! ### Part 6: Debug Query Logging Direct-Wire Observability -/

theorem debug_wire_exact_single_entry_when_logged
    (st : QueryLogState)
    (inp : DirectWireExecInput)
    (hlog : inp.queriesLogged = true) :
    let tr := execDirectWireDebug st inp
    tr.finalState.queriesLog.length = st.queriesLog.length + 1
    ∧ tr.wireLogWrites + tr.cursorLogWrites + tr.wrapperLogWrites = 1
    ∧ tr.outcome = inp.result := by
  unfold execDirectWireDebug
  cases inp.hasCursorPatch <;> cases inp.hasExecuteWrappers <;> simp [hlog]

theorem debug_wire_zero_double_logging
    (st : QueryLogState)
    (inp : DirectWireExecInput) :
    let tr := execDirectWireDebug st inp
    tr.wireLogWrites + tr.cursorLogWrites + tr.wrapperLogWrites ≤ 1
    ∧ ¬(tr.wireLogWrites > 0 ∧ tr.cursorLogWrites > 0)
    ∧ tr.wrapperLogWrites = 0 := by
  unfold execDirectWireDebug
  cases inp.hasCursorPatch <;>
    cases inp.queriesLogged <;>
    cases inp.hasExecuteWrappers <;>
    simp

theorem debug_wire_raised_still_logs_once
    (st : QueryLogState)
    (inp : DirectWireExecInput)
    (err : String)
    (hlog : inp.queriesLogged = true)
    (herr : inp.result = .raised err) :
    let tr := execDirectWireDebug st inp
    tr.finalState.queriesLog =
      st.queriesLog ++ [{ sql := inp.sql, durationUs := inp.durationUs, succeeded := false }]
    ∧ tr.wireLogWrites + tr.cursorLogWrites + tr.wrapperLogWrites = 1
    ∧ tr.outcome = .raised err := by
  unfold execDirectWireDebug
  cases inp.hasCursorPatch <;> cases inp.hasExecuteWrappers <;> simp [hlog, herr]

theorem debug_wire_zero_overhead_when_unlogged
    (st : QueryLogState)
    (inp : DirectWireExecInput)
    (hunlog : inp.queriesLogged = false) :
    let tr := execDirectWireDebug st inp
    tr.finalState = st
    ∧ tr.wireLogWrites = 0
    ∧ tr.cursorLogWrites = 0
    ∧ tr.wrapperLogWrites = 0 := by
  unfold execDirectWireDebug
  cases inp.hasCursorPatch <;> cases inp.hasExecuteWrappers <;> simp [hunlog]

theorem debug_wire_unpatched_stays_on_direct_wire
    (st : QueryLogState)
    (inp : DirectWireExecInput)
    (hunpatched : inp.hasCursorPatch = false) :
    (execDirectWireDebug st inp).route ≠ .delegatedCursorWrapper := by
  unfold execDirectWireDebug
  cases inp.queriesLogged <;> cases inp.hasExecuteWrappers <;> simp [hunpatched]

theorem debug_wire_batch_exact_log_count
    (inps : List DirectWireExecInput) :
    ∀ (st : QueryLogState),
      (execDirectWireBatch st inps).queriesLog.length =
        st.queriesLog.length + (inps.filter (fun i => i.queriesLogged)).length := by
  induction inps with
  | nil =>
    intro st
    simp [execDirectWireBatch]
  | cons inp rest ih =>
    intro st
    unfold execDirectWireBatch
    rw [ih]
    cases hlog : inp.queriesLogged with
    | true =>
      have h1 := (debug_wire_exact_single_entry_when_logged st inp hlog).1
      rw [h1]
      simp only [List.filter_cons, hlog, ↓reduceIte, List.length_cons]
      omega
    | false =>
      have h0 := (debug_wire_zero_overhead_when_unlogged st inp hlog).1
      rw [h0]
      simp only [List.filter_cons, hlog, Bool.false_eq_true, ↓reduceIte]

theorem debug_wire_batch_zero_overhead_when_all_unlogged
    (inps : List DirectWireExecInput)
    (hall : ∀ i ∈ inps, i.queriesLogged = false) :
    ∀ (st : QueryLogState), execDirectWireBatch st inps = st := by
  induction inps with
  | nil =>
    intro st
    rfl
  | cons inp rest ih =>
    intro st
    unfold execDirectWireBatch
    have h0 := (debug_wire_zero_overhead_when_unlogged st inp (hall inp (List.Mem.head _))).1
    rw [h0]
    exact ih (fun i hi => hall i (List.Mem.tail _ hi)) st

end Stochelo.AsyncTransactions
