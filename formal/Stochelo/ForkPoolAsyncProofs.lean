import Stochelo.ForkPoolAsync

namespace Stochelo.ForkPoolAsync

/-!
# Fork Safety & Async Pool Lifecycle Proofs (`ForkPoolAsyncProofs.lean`)

22 complete machine-checked theorems covering fork safety, async pool lifecycle, and async QuerySet invariants
(standard axioms only):
1.  `fork_isolation_never_reuses_parent_handles`
2.  `fork_isolation_updates_owner_pid`
3.  `fork_isolation_never_terminates_parent_socket`
4.  `fork_isolation_same_pid_preserves_state`
5.  `fork_reset_is_idempotent`
6.  `fork_session_child_use_rejects_and_discards`
7.  `fork_session_drop_in_child_never_terminates_parent`
8.  `checkout_idle_never_returns_closed`
9.  `checkout_idle_never_returns_lifetime_expired`
10. `checkout_idle_never_returns_idle_expired`
11. `checkout_idle_never_returns_stale`
12. `acquire_preserves_capacity_bound`
13. `acquire_when_full_times_out_and_increments_counter`
14. `checkin_evicts_lifetime_expired`
15. `checkin_preserves_idle_capacity_bound`
16. `invalid_zero_max_size_rejected`
17. `invalid_args_never_hit_pool`
18. `cached_aiter_and_acontains_hit_memory`
19. `aiterator_never_uses_result_cache`
20. `native_pool_iff_all_guards`
21. `in_atomic_routes_to_django_fallback`
22. `prefetch_related_routes_to_django_fallback`
-/

/-! ### Part 1: PID-Gated Fork Isolation Proofs -/

theorem fork_isolation_never_reuses_parent_handles
    {Handle : Type}
    (st : PidPoolState Handle)
    (childPid : Nat)
    (hDiff : childPid ≠ st.ownerPid) :
    (accessPidPool st childPid).liveHandles = [] := by
  have hNe : (st.ownerPid == childPid) = false := by
    simp [beq_eq_false_iff_ne, Ne.symm hDiff]
  simp [accessPidPool, hNe]

theorem fork_isolation_updates_owner_pid
    {Handle : Type}
    (st : PidPoolState Handle)
    (childPid : Nat) :
    (accessPidPool st childPid).ownerPid = childPid := by
  unfold accessPidPool
  cases hEq : (st.ownerPid == childPid) with
  | true =>
    have hPid : st.ownerPid = childPid := beq_iff_eq.mp hEq
    simpa [hEq] using hPid
  | false =>
    simp

theorem fork_isolation_never_terminates_parent_socket
    {Handle : Type}
    (st : PidPoolState Handle)
    (currentPid : Nat)
    (hHealthy : st.parentSocketTerminated = false) :
    (accessPidPool st currentPid).parentSocketTerminated = false := by
  unfold accessPidPool
  cases hEq : (st.ownerPid == currentPid) with
  | true => simpa using hHealthy
  | false => simpa using hHealthy

theorem fork_isolation_same_pid_preserves_state
    {Handle : Type}
    (st : PidPoolState Handle) :
    accessPidPool st st.ownerPid = st := by
  simp [accessPidPool]

theorem fork_reset_is_idempotent
    {Handle : Type}
    (st : PidPoolState Handle)
    (pid : Nat) :
    accessPidPool (accessPidPool st pid) pid = accessPidPool st pid := by
  unfold accessPidPool
  cases hEq : (st.ownerPid == pid) with
  | true =>
    simp [hEq]
  | false =>
    simp

theorem fork_session_child_use_rejects_and_discards
    (sess : PidSessionState)
    (childPid : Nat)
    (hDiff : childPid ≠ sess.ownerPid)
    (hHealthy : sess.parentSocketTerminated = false) :
    (useSession sess childPid).1 = .error (.forkedPidMismatch sess.ownerPid childPid) ∧
      (useSession sess childPid).2.handleOpen = false ∧
      (useSession sess childPid).2.parentSocketTerminated = false := by
  have hNe : (sess.ownerPid == childPid) = false := by
    simp [beq_eq_false_iff_ne, Ne.symm hDiff]
  simp [useSession, hNe, hHealthy]

theorem fork_session_drop_in_child_never_terminates_parent
    (sess : PidSessionState)
    (childPid : Nat)
    (hDiff : childPid ≠ sess.ownerPid)
    (hHealthy : sess.parentSocketTerminated = false) :
    (dropSession sess childPid).handleOpen = false ∧
      (dropSession sess childPid).parentSocketTerminated = false := by
  have hNe : (sess.ownerPid == childPid) = false := by
    simp [beq_eq_false_iff_ne, Ne.symm hDiff]
  simp [dropSession, hNe, hHealthy]

/-! ### Part 2: Configurable Async Pool Capacity & Eviction Proofs -/

theorem checkout_idle_never_returns_closed
    (cfg : PoolConfig)
    (now : Nat)
    (idle : List PoolConn)
    (c : PoolConn)
    (rem : List PoolConn)
    (idleEv lifeEv : Nat)
    (hPick : checkoutIdle cfg now idle = (some c, rem, idleEv, lifeEv)) :
    c.closed = false := by
  induction idle generalizing rem idleEv lifeEv with
  | nil =>
    simp [checkoutIdle] at hPick
  | cons hd tl ih =>
    unfold checkoutIdle at hPick
    cases hClosed : hd.closed with
    | true =>
      simp only [hClosed, ↓reduceIte] at hPick
      exact ih rem idleEv lifeEv hPick
    | false =>
      simp only [hClosed, Bool.false_eq_true, ↓reduceIte] at hPick
      cases hLife : isLifetimeExpired cfg hd now with
      | true =>
        simp only [hLife, ↓reduceIte] at hPick
        cases hRec : checkoutIdle cfg now tl with
        | mk r rest1 =>
          cases rest1 with
          | mk rm rest2 =>
            cases rest2 with
            | mk ie le =>
              rw [hRec] at hPick
              simp only [Prod.mk.injEq] at hPick
              rcases hPick with ⟨hr, _, _, _⟩
              subst hr
              exact ih rm ie le hRec
      | false =>
        simp only [hLife, Bool.false_eq_true, ↓reduceIte] at hPick
        cases hIdle : isIdleExpired cfg hd now with
        | true =>
          simp only [hIdle, ↓reduceIte] at hPick
          cases hRec : checkoutIdle cfg now tl with
          | mk r rest1 =>
            cases rest1 with
            | mk rm rest2 =>
              cases rest2 with
              | mk ie le =>
                rw [hRec] at hPick
                simp only [Prod.mk.injEq] at hPick
                rcases hPick with ⟨hr, _, _, _⟩
                subst hr
                exact ih rm ie le hRec
        | false =>
          simp only [hIdle, Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq, Option.some.injEq] at hPick
          rcases hPick with ⟨hc, _, _, _⟩
          subst hc
          rfl

theorem checkout_idle_never_returns_lifetime_expired
    (cfg : PoolConfig)
    (now : Nat)
    (idle : List PoolConn)
    (c : PoolConn)
    (rem : List PoolConn)
    (idleEv lifeEv : Nat)
    (hPick : checkoutIdle cfg now idle = (some c, rem, idleEv, lifeEv)) :
    isLifetimeExpired cfg c now = false := by
  induction idle generalizing rem idleEv lifeEv with
  | nil =>
    simp [checkoutIdle] at hPick
  | cons hd tl ih =>
    unfold checkoutIdle at hPick
    cases hClosed : hd.closed with
    | true =>
      simp only [hClosed, ↓reduceIte] at hPick
      exact ih rem idleEv lifeEv hPick
    | false =>
      simp only [hClosed, Bool.false_eq_true, ↓reduceIte] at hPick
      cases hLife : isLifetimeExpired cfg hd now with
      | true =>
        simp only [hLife, ↓reduceIte] at hPick
        cases hRec : checkoutIdle cfg now tl with
        | mk r rest1 =>
          cases rest1 with
          | mk rm rest2 =>
            cases rest2 with
            | mk ie le =>
              rw [hRec] at hPick
              simp only [Prod.mk.injEq] at hPick
              rcases hPick with ⟨hr, _, _, _⟩
              subst hr
              exact ih rm ie le hRec
      | false =>
        simp only [hLife, Bool.false_eq_true, ↓reduceIte] at hPick
        cases hIdle : isIdleExpired cfg hd now with
        | true =>
          simp only [hIdle, ↓reduceIte] at hPick
          cases hRec : checkoutIdle cfg now tl with
          | mk r rest1 =>
            cases rest1 with
            | mk rm rest2 =>
              cases rest2 with
              | mk ie le =>
                rw [hRec] at hPick
                simp only [Prod.mk.injEq] at hPick
                rcases hPick with ⟨hr, _, _, _⟩
                subst hr
                exact ih rm ie le hRec
        | false =>
          simp only [hIdle, Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq, Option.some.injEq] at hPick
          rcases hPick with ⟨hc, _, _, _⟩
          subst hc
          simpa [isLifetimeExpired] using hLife

theorem checkout_idle_never_returns_idle_expired
    (cfg : PoolConfig)
    (now : Nat)
    (idle : List PoolConn)
    (c : PoolConn)
    (rem : List PoolConn)
    (idleEv lifeEv : Nat)
    (hValid : validPoolConfig cfg = true)
    (hPick : checkoutIdle cfg now idle = (some c, rem, idleEv, lifeEv)) :
    isIdleExpired cfg c now = false := by
  have hIdlePos : validPositiveOpt cfg.idleTimeout = true := by
    unfold validPoolConfig at hValid
    simp only [Bool.and_eq_true] at hValid
    exact hValid.1.1.2
  induction idle generalizing rem idleEv lifeEv with
  | nil =>
    simp [checkoutIdle] at hPick
  | cons hd tl ih =>
    unfold checkoutIdle at hPick
    cases hClosed : hd.closed with
    | true =>
      simp only [hClosed, ↓reduceIte] at hPick
      exact ih rem idleEv lifeEv hPick
    | false =>
      simp only [hClosed, Bool.false_eq_true, ↓reduceIte] at hPick
      cases hLife : isLifetimeExpired cfg hd now with
      | true =>
        simp only [hLife, ↓reduceIte] at hPick
        cases hRec : checkoutIdle cfg now tl with
        | mk r rest1 =>
          cases rest1 with
          | mk rm rest2 =>
            cases rest2 with
            | mk ie le =>
              rw [hRec] at hPick
              simp only [Prod.mk.injEq] at hPick
              rcases hPick with ⟨hr, _, _, _⟩
              subst hr
              exact ih rm ie le hRec
      | false =>
        simp only [hLife, Bool.false_eq_true, ↓reduceIte] at hPick
        cases hIdle : isIdleExpired cfg hd now with
        | true =>
          simp only [hIdle, ↓reduceIte] at hPick
          cases hRec : checkoutIdle cfg now tl with
          | mk r rest1 =>
            cases rest1 with
            | mk rm rest2 =>
              cases rest2 with
              | mk ie le =>
                rw [hRec] at hPick
                simp only [Prod.mk.injEq] at hPick
                rcases hPick with ⟨hr, _, _, _⟩
                subst hr
                exact ih rm ie le hRec
        | false =>
          simp only [hIdle, Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq, Option.some.injEq] at hPick
          rcases hPick with ⟨hc, _, _, _⟩
          subst hc
          unfold isIdleExpired
          cases hOpt : cfg.idleTimeout with
          | none => rfl
          | some lim =>
            rw [hOpt] at hIdlePos
            have hLim : lim ≥ 1 := of_decide_eq_true hIdlePos
            simp only [Nat.sub_self, decide_eq_false_iff_not]
            omega

theorem checkout_idle_never_returns_stale
    (cfg : PoolConfig)
    (now : Nat)
    (idle : List PoolConn)
    (c : PoolConn)
    (rem : List PoolConn)
    (idleEv lifeEv : Nat)
    (hValid : validPoolConfig cfg = true)
    (hPick : checkoutIdle cfg now idle = (some c, rem, idleEv, lifeEv)) :
    isStaleConn cfg c now = false := by
  have hClosed := checkout_idle_never_returns_closed cfg now idle c rem idleEv lifeEv hPick
  have hLife := checkout_idle_never_returns_lifetime_expired cfg now idle c rem idleEv lifeEv hPick
  have hIdle :=
    checkout_idle_never_returns_idle_expired cfg now idle c rem idleEv lifeEv hValid hPick
  simp [isStaleConn, hClosed, hLife, hIdle]

theorem acquire_preserves_capacity_bound
    (st : PoolState)
    (now : Nat)
    (hBound : st.inUse ≤ st.cfg.maxSize) :
    (acquireAndCheckout st now).2.inUse ≤ st.cfg.maxSize := by
  unfold acquireAndCheckout
  split
  · rename_i hLt
    cases hPick : checkoutIdle st.cfg now st.idle with
    | mk opt rest1 =>
      cases rest1 with
      | mk rem rest2 =>
        cases rest2 with
        | mk ie le =>
          cases opt with
          | none =>
            simp only []
            omega
          | some c =>
            simp only []
            omega
  · exact hBound

theorem acquire_when_full_times_out_and_increments_counter
    (st : PoolState)
    (now : Nat)
    (hFull : st.inUse = st.cfg.maxSize) :
    (acquireAndCheckout st now).1 = .error .acquireTimeout ∧
      (acquireAndCheckout st now).2.totalAcquireTimeouts = st.totalAcquireTimeouts + 1 ∧
      (acquireAndCheckout st now).2.inUse = st.cfg.maxSize := by
  simp [acquireAndCheckout, hFull]

theorem checkin_evicts_lifetime_expired
    (st : PoolState)
    (c : PoolConn)
    (now : Nat)
    (hOpen : c.closed = false)
    (hExpired : isLifetimeExpired st.cfg c now = true) :
    (checkin st c now).idle = st.idle ∧
      (checkin st c now).totalLifetimeEvictions = st.totalLifetimeEvictions + 1 := by
  simp [checkin, hOpen, hExpired]

theorem checkin_preserves_idle_capacity_bound
    (st : PoolState)
    (c : PoolConn)
    (now : Nat)
    (hBound : st.idle.length ≤ st.cfg.maxSize) :
    (checkin st c now).idle.length ≤ st.cfg.maxSize := by
  unfold checkin
  cases hClosed : c.closed with
  | true => simpa using hBound
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    cases hExp : isLifetimeExpired st.cfg c now with
    | true => simpa using hBound
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      split
      · rename_i hLt
        simp only [List.length_cons]
        omega
      · exact hBound

theorem invalid_zero_max_size_rejected
    (idleOpt lifeOpt acqOpt : Option Nat) :
    validPoolConfig
      { maxSize := 0
        idleTimeout := idleOpt
        maxLifetime := lifeOpt
        acquireTimeout := acqOpt } = false := by
  simp [validPoolConfig]

/-! ### Part 3: Routing Soundness for 6 Async QuerySet Methods -/

theorem invalid_args_never_hit_pool
    (m : AsyncQsMethod)
    (g : AsyncMethodGuards)
    (hInvalid : g.validMethodArgs = false) :
    routeAsyncMethod m g = .validationError := by
  simp [routeAsyncMethod, hInvalid]

theorem cached_aiter_and_acontains_hit_memory
    (g : AsyncMethodGuards)
    (hValid : g.validMethodArgs = true)
    (hCached : g.hasResultCache = true) :
    routeAsyncMethod .aiter g = .cachedMemory ∧
      routeAsyncMethod .acontains g = .cachedMemory := by
  simp [routeAsyncMethod, usesResultCache, hValid, hCached]

theorem aiterator_never_uses_result_cache
    (g : AsyncMethodGuards) :
    routeAsyncMethod .aiterator g ≠ .cachedMemory := by
  unfold routeAsyncMethod usesResultCache
  cases g.validMethodArgs <;> cases poolGuardsHold g <;> simp

theorem native_pool_iff_all_guards
    (m : AsyncQsMethod)
    (g : AsyncMethodGuards) :
    routeAsyncMethod m g = .nativeAsyncPool ↔
      g.validMethodArgs = true ∧
      !(usesResultCache m && g.hasResultCache) = true ∧
      g.directDriverEnabled = true ∧
      g.isPostgres = true ∧
      g.autocommit = true ∧
      g.inAtomicBlock = false ∧
      g.debugOrWrapped = false ∧
      g.standardQsMethod = true ∧
      g.supportedPlanAndTypes = true ∧
      g.hasPrefetchRelated = false := by
  unfold routeAsyncMethod poolGuardsHold
  cases g.validMethodArgs <;>
    cases usesResultCache m <;>
    cases g.hasResultCache <;>
    cases g.directDriverEnabled <;>
    cases g.isPostgres <;>
    cases g.autocommit <;>
    cases g.inAtomicBlock <;>
    cases g.debugOrWrapped <;>
    cases g.standardQsMethod <;>
    cases g.supportedPlanAndTypes <;>
    cases g.hasPrefetchRelated <;>
    simp

theorem in_atomic_routes_to_django_fallback
    (m : AsyncQsMethod)
    (g : AsyncMethodGuards)
    (hValid : g.validMethodArgs = true)
    (hNoCache : (usesResultCache m && g.hasResultCache) = false)
    (hAtomic : g.inAtomicBlock = true) :
    routeAsyncMethod m g = .djangoFallback := by
  simp [routeAsyncMethod, poolGuardsHold, hValid, hNoCache, hAtomic]

theorem prefetch_related_routes_to_django_fallback
    (m : AsyncQsMethod)
    (g : AsyncMethodGuards)
    (hValid : g.validMethodArgs = true)
    (hNoCache : (usesResultCache m && g.hasResultCache) = false)
    (hPrefetch : g.hasPrefetchRelated = true) :
    routeAsyncMethod m g = .djangoFallback := by
  simp [routeAsyncMethod, poolGuardsHold, hValid, hNoCache, hPrefetch]

#print axioms fork_isolation_never_reuses_parent_handles
#print axioms fork_isolation_updates_owner_pid
#print axioms fork_isolation_never_terminates_parent_socket
#print axioms fork_isolation_same_pid_preserves_state
#print axioms fork_reset_is_idempotent
#print axioms fork_session_child_use_rejects_and_discards
#print axioms fork_session_drop_in_child_never_terminates_parent
#print axioms checkout_idle_never_returns_closed
#print axioms checkout_idle_never_returns_lifetime_expired
#print axioms checkout_idle_never_returns_idle_expired
#print axioms checkout_idle_never_returns_stale
#print axioms acquire_preserves_capacity_bound
#print axioms acquire_when_full_times_out_and_increments_counter
#print axioms checkin_evicts_lifetime_expired
#print axioms checkin_preserves_idle_capacity_bound
#print axioms invalid_zero_max_size_rejected
#print axioms invalid_args_never_hit_pool
#print axioms cached_aiter_and_acontains_hit_memory
#print axioms aiterator_never_uses_result_cache
#print axioms native_pool_iff_all_guards
#print axioms in_atomic_routes_to_django_fallback
#print axioms prefetch_related_routes_to_django_fallback

end Stochelo.ForkPoolAsync
