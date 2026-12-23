import Stochelo.Wave22ProdReadiness

namespace Stochelo.Wave22ProdReadiness

/-! ### Part 1 Proofs: Bounded Prepared-Statement LRU Cache -/

private theorem mem_removeKey_iff (k y : StmtKey) (xs : List StmtKey) :
    y ∈ removeKey k xs ↔ y ∈ xs ∧ y ≠ k := by
  unfold removeKey
  simp [List.mem_filter]

private theorem removeKey_length_lt_of_mem (k : StmtKey) :
    ∀ xs : List StmtKey, k ∈ xs → (removeKey k xs).length + 1 ≤ xs.length
  | [], h => by cases h
  | x :: rest, h => by
    unfold removeKey
    by_cases hxk : x = k
    · subst hxk
      simp only [List.filter_cons, bne_self_eq_false, Bool.false_eq_true, ↓reduceIte,
        List.length_cons]
      exact Nat.succ_le_succ (List.length_filter_le _ _)
    · have hne : (x != k) = true := bne_iff_ne.mpr hxk
      have hmem : k ∈ rest := by
        cases h with
        | head => exact absurd rfl hxk
        | tail _ hr => exact hr
      simp only [List.filter_cons, hne, ↓reduceIte, List.length_cons]
      exact Nat.succ_le_succ (removeKey_length_lt_of_mem k rest hmem)

private theorem removeKey_nodup (k : StmtKey) (xs : List StmtKey) (hnd : xs.Nodup) :
    (removeKey k xs).Nodup := by
  unfold removeKey
  exact hnd.filter _

private theorem popLast_props :
    ∀ (xs init : List StmtKey) (ev : StmtKey),
      popLast xs = (init, some ev) →
      xs ≠ [] ∧ init.length + 1 = xs.length ∧ ev ∈ xs ∧ (∀ y ∈ init, y ∈ xs)
  | [], _, _, h => by simp [popLast] at h
  | [x], init, ev, h => by
    simp only [popLast, Prod.mk.injEq, Option.some.injEq] at h
    rcases h with ⟨rfl, rfl⟩
    refine ⟨List.cons_ne_nil _ _, rfl, List.Mem.head _, ?_⟩
    intro y hy
    cases hy
  | x :: y :: tl, init, ev, h => by
    simp only [popLast] at h
    cases hsub : popLast (y :: tl) with
    | mk init' last' =>
      rw [hsub] at h
      simp only [Prod.mk.injEq] at h
      rcases h with ⟨rfl, hlast⟩
      subst hlast
      rcases popLast_props (y :: tl) init' ev hsub with ⟨_, hlen, hev, hmem⟩
      refine ⟨List.cons_ne_nil _ _, ?_, List.Mem.tail _ hev, ?_⟩
      · simp only [List.length_cons] at hlen ⊢
        omega
      · intro z hz
        cases hz with
        | head => exact List.Mem.head _
        | tail _ hz' => exact List.Mem.tail _ (hmem z hz')

private theorem popLast_some_of_ne_nil :
    ∀ (xs : List StmtKey), xs ≠ [] → ∃ init ev, popLast xs = (init, some ev)
  | [], h => absurd rfl h
  | [x], _ => ⟨[], x, rfl⟩
  | x :: y :: tl, _ => by
    rcases popLast_some_of_ne_nil (y :: tl) (List.cons_ne_nil _ _) with ⟨init', ev, hsub⟩
    refine ⟨x :: init', ev, ?_⟩
    simp only [popLast, hsub]

private theorem popLast_nodup :
    ∀ (xs init : List StmtKey) (ev : StmtKey),
      xs.Nodup → popLast xs = (init, some ev) → init.Nodup ∧ ev ∉ init
  | [], _, _, _, h => by simp [popLast] at h
  | [x], init, ev, _, h => by
    simp only [popLast, Prod.mk.injEq, Option.some.injEq] at h
    rcases h with ⟨rfl, rfl⟩
    exact ⟨List.nodup_nil, by simp⟩
  | x :: y :: tl, init, ev, hnd, h => by
    simp only [popLast] at h
    cases hsub : popLast (y :: tl) with
    | mk init' last' =>
      rw [hsub] at h
      simp only [Prod.mk.injEq] at h
      rcases h with ⟨rfl, hlast⟩
      subst hlast
      rcases List.nodup_cons.mp hnd with ⟨hx_not, hnd_rest⟩
      rcases popLast_props (y :: tl) init' ev hsub with ⟨_, _, hev_mem, hsub_mem⟩
      rcases popLast_nodup (y :: tl) init' ev hnd_rest hsub with ⟨hnd_init', hev_not_init'⟩
      have hx_not_init' : x ∉ init' := fun hx => hx_not (hsub_mem x hx)
      have hev_ne_x : ev ≠ x := fun heq => hx_not (heq ▸ hev_mem)
      constructor
      · exact List.nodup_cons.mpr ⟨hx_not_init', hnd_init'⟩
      · intro hmem
        cases hmem with
        | head => exact hev_ne_x rfl
        | tail _ htl => exact hev_not_init' htl

theorem lruInsert_len_le_cap
    (c : StmtLruCache) (k : StmtKey)
    (hbound : c.entries.length ≤ c.cap) :
    (lruInsert c k).1.entries.length ≤ c.cap
    ∧ (c.cap = 0 → (lruInsert c k).1.entries = []) := by
  unfold lruInsert
  by_cases hcap0 : c.cap = 0
  · simp [hcap0]
  · have hcap_beq : (c.cap == 0) = false := beq_false_of_ne hcap0
    refine ⟨?_, fun h => absurd h hcap0⟩
    simp only [hcap_beq, Bool.false_eq_true, ↓reduceIte]
    cases hcont : c.entries.contains k with
    | true =>
      simp only [↓reduceIte, List.length_cons]
      have hmem : k ∈ c.entries := List.contains_iff_mem.mp hcont
      have hlt := removeKey_length_lt_of_mem k c.entries hmem
      omega
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      by_cases hroom : c.entries.length < c.cap
      · simp only [hroom, ↓reduceIte, List.length_cons]
        omega
      · simp only [hroom, ↓reduceIte]
        have hne : c.entries ≠ [] := by
          intro hemp
          rw [hemp] at hroom
          simp only [List.length_nil] at hroom
          omega
        rcases popLast_some_of_ne_nil c.entries hne with ⟨init, ev, hpop⟩
        rcases popLast_props c.entries init ev hpop with ⟨_, hlen, _, _⟩
        rw [hpop]
        simp only [List.length_cons]
        omega

theorem lruInsert_evicts_only_at_cap
    (c : StmtLruCache) (k : StmtKey) (ev : StmtKey)
    (hbound : c.entries.length ≤ c.cap)
    (hevict : (lruInsert c k).2 = some ev) :
    c.cap > 0 ∧ c.entries.length = c.cap ∧ k ∉ c.entries ∧ ev ∈ c.entries := by
  unfold lruInsert at hevict
  by_cases hcap0 : c.cap = 0
  · simp [hcap0] at hevict
  · have hcap_beq : (c.cap == 0) = false := beq_false_of_ne hcap0
    simp only [hcap_beq, Bool.false_eq_true, ↓reduceIte] at hevict
    cases hcont : c.entries.contains k with
    | true =>
      rw [hcont] at hevict
      simp at hevict
    | false =>
      rw [hcont] at hevict
      simp only [Bool.false_eq_true, ↓reduceIte] at hevict
      by_cases hroom : c.entries.length < c.cap
      · simp [hroom] at hevict
      · simp only [hroom, ↓reduceIte] at hevict
        cases hpop : popLast c.entries with
        | mk init last =>
          rw [hpop] at hevict
          simp only at hevict
          subst hevict
          rcases popLast_props c.entries init ev hpop with ⟨_, _, hev_mem, _⟩
          have hk_not : k ∉ c.entries := by
            intro hk
            have ht : c.entries.contains k = true := List.contains_iff_mem.mpr hk
            rw [hcont] at ht
            cases ht
          exact ⟨by omega, by omega, hk_not, hev_mem⟩

theorem lruInsert_isSome_evicts_only_at_cap
    (c : StmtLruCache) (k : StmtKey)
    (hbound : c.entries.length ≤ c.cap)
    (hsome : (lruInsert c k).2.isSome = true) :
    ∃ ev, (lruInsert c k).2 = some ev
      ∧ c.cap > 0 ∧ c.entries.length = c.cap ∧ k ∉ c.entries ∧ ev ∈ c.entries := by
  cases hev : (lruInsert c k).2 with
  | none =>
    rw [hev] at hsome
    simp at hsome
  | some ev =>
    exact ⟨ev, rfl, lruInsert_evicts_only_at_cap c k ev hbound hev⟩

theorem lruInsert_preserves_nodup
    (c : StmtLruCache) (k : StmtKey)
    (hnd : c.entries.Nodup) :
    (lruInsert c k).1.entries.Nodup := by
  unfold lruInsert
  by_cases hcap0 : c.cap = 0
  · simp [hcap0]
  · have hcap_beq : (c.cap == 0) = false := beq_false_of_ne hcap0
    simp only [hcap_beq, Bool.false_eq_true, ↓reduceIte]
    cases hcont : c.entries.contains k with
    | true =>
      simp only [↓reduceIte]
      have hk_not : k ∉ removeKey k c.entries := by
        intro hmem
        exact (mem_removeKey_iff k k c.entries).mp hmem |>.2 rfl
      exact List.nodup_cons.mpr ⟨hk_not, removeKey_nodup k c.entries hnd⟩
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      have hk_not : k ∉ c.entries := by
        intro hk
        have ht : c.entries.contains k = true := List.contains_iff_mem.mpr hk
        rw [hcont] at ht
        cases ht
      by_cases hroom : c.entries.length < c.cap
      · simp only [hroom, ↓reduceIte]
        exact List.nodup_cons.mpr ⟨hk_not, hnd⟩
      · simp only [hroom, ↓reduceIte]
        have hne : c.entries ≠ [] := by
          intro hemp
          rw [hemp] at hroom
          simp only [List.length_nil] at hroom
          omega
        rcases popLast_some_of_ne_nil c.entries hne with ⟨init, ev, hpop⟩
        rcases popLast_props c.entries init ev hpop with ⟨_, _, _, hsub⟩
        rcases popLast_nodup c.entries init ev hnd hpop with ⟨hnd_init, _⟩
        rw [hpop]
        exact List.nodup_cons.mpr ⟨fun hk => hk_not (hsub k hk), hnd_init⟩

theorem lruLookup_preserves_bound_and_nodup
    (c : StmtLruCache) (k : StmtKey)
    (hbound : c.entries.length ≤ c.cap)
    (hnd : c.entries.Nodup) :
    let res := lruLookup c k
    res.1 = c.entries.contains k
    ∧ res.2.entries.length ≤ c.cap
    ∧ res.2.entries.Nodup := by
  unfold lruLookup
  cases hcont : c.entries.contains k with
  | true =>
    simp only [↓reduceIte, true_and]
    have hmem : k ∈ c.entries := List.contains_iff_mem.mp hcont
    have hlt := removeKey_length_lt_of_mem k c.entries hmem
    have hk_not : k ∉ removeKey k c.entries := by
      intro hm
      exact (mem_removeKey_iff k k c.entries).mp hm |>.2 rfl
    exact ⟨by simp only [List.length_cons]; omega,
           List.nodup_cons.mpr ⟨hk_not, removeKey_nodup k c.entries hnd⟩⟩
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    exact ⟨trivial, hbound, hnd⟩

theorem lruInvalidateAll_empty (c : StmtLruCache) :
    (lruInvalidateAll c).entries = [] ∧ (lruInvalidateAll c).entries.length = 0 := by
  exact ⟨rfl, rfl⟩

/-! ### Part 2 Proofs: Bounded Fork-Safe Sync Connection Pool -/

private theorem popReusableIdle_some_props
    (limits : SyncPoolLimits) (now : Nat) :
    ∀ (xs : List ConnMeta) (conn : ConnMeta) (rem : List ConnMeta),
      popReusableIdle limits now xs = (some conn, rem) →
      rem.length + 1 ≤ xs.length
      ∧ conn.healthy = true
      ∧ conn.inTx = false
      ∧ connLifetimeExpired limits conn now = false
  | [], _, _, h => by simp [popReusableIdle] at h
  | c :: rest, conn, rem, h => by
    unfold popReusableIdle at h
    cases hre : isConnReusable limits c now with
    | true =>
      simp only [hre, ↓reduceIte, Prod.mk.injEq, Option.some.injEq] at h
      rcases h with ⟨rfl, rfl⟩
      unfold isConnReusable at hre
      simp only [Bool.and_eq_true, Bool.not_eq_true'] at hre
      rcases hre with ⟨⟨⟨hh, htx⟩, hlife⟩, _⟩
      refine ⟨by simp, hh, htx, ?_⟩
      unfold connLifetimeExpired at hlife ⊢
      exact hlife
    | false =>
      simp only [hre, Bool.false_eq_true, ↓reduceIte] at h
      rcases popReusableIdle_some_props limits now rest conn rem h with ⟨hlen, hh, htx, hlife⟩
      exact ⟨by simp only [List.length_cons]; omega, hh, htx, hlife⟩

private theorem popReusableIdle_none_nil
    (limits : SyncPoolLimits) (now : Nat) :
    ∀ (xs rem : List ConnMeta),
      popReusableIdle limits now xs = (none, rem) → rem = []
  | [], rem, h => by
    simp only [popReusableIdle, Prod.mk.injEq] at h
    exact h.2.symm
  | c :: rest, rem, h => by
    unfold popReusableIdle at h
    cases hre : isConnReusable limits c now with
    | true =>
      simp [hre] at h
    | false =>
      simp only [hre, Bool.false_eq_true, ↓reduceIte] at h
      exact popReusableIdle_none_nil limits now rest rem h

theorem poolAfterFork_isolated (st : PoolState) (childPid : Nat) :
    let child := poolAfterFork st childPid
    child.ownerPid = childPid
    ∧ child.inUse = 0
    ∧ child.idle = []
    ∧ child.inUse + child.idle.length ≤ child.maxSize := by
  simp [poolAfterFork]

theorem poolAcquire_respects_bound
    (st : PoolState) (limits : SyncPoolLimits) (currentPid now : Nat)
    (hbound : st.inUse + st.idle.length ≤ st.maxSize) :
    let res := poolAcquire st limits currentPid now
    res.2.inUse + res.2.idle.length ≤ res.2.maxSize
    ∧ res.2.maxSize = st.maxSize
    ∧ res.2.ownerPid = currentPid := by
  unfold poolAcquire
  by_cases hpid : st.ownerPid = currentPid
  · have hbeq : (st.ownerPid == currentPid) = true := beq_iff_eq.mpr hpid
    simp only [hbeq, ↓reduceIte]
    cases hpop : popReusableIdle limits now st.idle with
    | mk reusedOpt remIdle =>
      cases reusedOpt with
      | some conn =>
        rcases popReusableIdle_some_props limits now st.idle conn remIdle hpop with ⟨hlen, _, _, _⟩
        by_cases hlt : st.inUse + remIdle.length < st.maxSize
        · simp only [hlt, ↓reduceIte]
          exact ⟨by omega, trivial, hpid⟩
        · simp only [hlt, ↓reduceIte]
          exact ⟨by omega, trivial, hpid⟩
      | none =>
        have hrem_nil : remIdle = [] := popReusableIdle_none_nil limits now st.idle remIdle hpop
        subst hrem_nil
        by_cases hlt : st.inUse < st.maxSize
        · simp only [hlt, ↓reduceIte, List.length_nil]
          exact ⟨by omega, trivial, hpid⟩
        · simp only [hlt, ↓reduceIte, List.length_nil]
          exact ⟨by omega, trivial, hpid⟩
  · have hbeq : (st.ownerPid == currentPid) = false := beq_false_of_ne hpid
    simp only [hbeq, Bool.false_eq_true, ↓reduceIte, poolAfterFork, popReusableIdle]
    by_cases hlt : 0 < st.maxSize
    · simp only [hlt, ↓reduceIte, List.length_nil]
      exact ⟨by omega, trivial, trivial⟩
    · simp only [hlt, ↓reduceIte, List.length_nil]
      exact ⟨by omega, trivial, trivial⟩

theorem poolAcquire_never_returns_unhealthy_or_expired
    (st : PoolState) (limits : SyncPoolLimits) (currentPid now : Nat) (conn : ConnMeta) :
    ((poolAcquire st limits currentPid now).1 = .reused conn
      ∨ (poolAcquire st limits currentPid now).1 = .created conn) →
    conn.healthy = true ∧ conn.inTx = false := by
  unfold poolAcquire
  by_cases hpid : st.ownerPid = currentPid
  · have hbeq : (st.ownerPid == currentPid) = true := beq_iff_eq.mpr hpid
    simp only [hbeq, ↓reduceIte]
    cases hpop : popReusableIdle limits now st.idle with
    | mk reusedOpt remIdle =>
      cases reusedOpt with
      | some picked =>
        rcases popReusableIdle_some_props limits now st.idle picked remIdle hpop with ⟨_, hh, htx, _⟩
        by_cases hlt : st.inUse + remIdle.length < st.maxSize
        · simp only [hlt, ↓reduceIte, AcquireOutcome.reused.injEq, reduceCtorEq, or_false]
          intro heq
          subst heq
          exact ⟨hh, htx⟩
        · simp [hlt]
      | none =>
        by_cases hlt : st.inUse < st.maxSize
        · simp only [hlt, ↓reduceIte, reduceCtorEq, AcquireOutcome.created.injEq, false_or]
          intro heq
          subst heq
          exact ⟨rfl, rfl⟩
        · simp [hlt]
  · have hbeq : (st.ownerPid == currentPid) = false := beq_false_of_ne hpid
    simp only [hbeq, Bool.false_eq_true, ↓reduceIte, poolAfterFork, popReusableIdle]
    by_cases hlt : 0 < st.maxSize
    · simp only [hlt, ↓reduceIte, reduceCtorEq, AcquireOutcome.created.injEq, false_or]
      intro heq
      subst heq
      exact ⟨rfl, rfl⟩
    · simp [hlt]

theorem poolAcquire_after_fork_never_reuses_parent
    (st : PoolState) (limits : SyncPoolLimits) (currentPid now : Nat)
    (hfork : st.ownerPid ≠ currentPid) (conn : ConnMeta) :
    (poolAcquire st limits currentPid now).1 ≠ .reused conn := by
  unfold poolAcquire
  have hneq : (st.ownerPid == currentPid) = false := beq_false_of_ne hfork
  simp only [hneq, Bool.false_eq_true, ↓reduceIte, poolAfterFork, popReusableIdle]
  by_cases hlt : 0 < st.maxSize <;> simp [hlt]

theorem poolRelease_respects_bound
    (st : PoolState) (limits : SyncPoolLimits) (conn : ConnMeta)
    (currentPid now : Nat) (txResetOk : Bool)
    (hbound : st.inUse + st.idle.length ≤ st.maxSize) :
    let res := poolRelease st limits conn currentPid now txResetOk
    res.2.inUse + res.2.idle.length ≤ res.2.maxSize
    ∧ (conn.healthy = false → res.1 = .discarded)
    ∧ (connLifetimeExpired limits conn now = true → res.1 = .discarded)
    ∧ (conn.inTx = true → txResetOk = false → res.1 = .discarded)
    ∧ (∀ c, res.1 = .returned c →
        c.healthy = true ∧ c.inTx = false ∧ connLifetimeExpired limits c now = false) := by
  unfold poolRelease
  by_cases hpid : st.ownerPid = currentPid
  · have hneq : (st.ownerPid != currentPid) = false := by
      simp [hpid]
    simp only [hneq, Bool.false_eq_true, ↓reduceIte]
    cases hret : isConnReturnable limits conn now txResetOk with
    | true =>
      by_cases hlt : st.inUse - 1 + st.idle.length < st.maxSize
      · simp only [Bool.true_and, decide_eq_true_eq, hlt, ↓reduceIte]
        unfold isConnReturnable at hret
        simp only [Bool.and_eq_true, Bool.not_eq_true', Bool.or_eq_true] at hret
        rcases hret with ⟨⟨hh, hlife⟩, htx⟩
        refine ⟨by simp only [List.length_cons]; omega, ?_, ?_, ?_, ?_⟩
        · intro hbad
          rw [hbad] at hh
          cases hh
        · intro hexp
          rw [hexp] at hlife
          cases hlife
        · intro hin hno
          rw [hin, hno] at htx
          simp at htx
        · intro c heq
          cases heq
          refine ⟨hh, rfl, ?_⟩
          unfold connLifetimeExpired at hlife ⊢
          exact hlife
      · simp only [Bool.true_and, decide_eq_true_eq, hlt, ↓reduceIte]
        refine ⟨by omega, ?_⟩
        simp
    | false =>
      simp only [Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      refine ⟨by omega, ?_⟩
      simp
  · have hneq : (st.ownerPid != currentPid) = true := bne_iff_ne.mpr hpid
    simp only [hneq, ↓reduceIte, poolAfterFork, List.length_nil]
    refine ⟨by omega, ?_⟩
    simp

theorem poolRelease_preserves_idle_hygiene
    (st : PoolState) (limits : SyncPoolLimits) (conn : ConnMeta)
    (currentPid now : Nat) (txResetOk : Bool)
    (hclean : ∀ c ∈ st.idle, c.healthy = true ∧ c.inTx = false) :
    ∀ c ∈ (poolRelease st limits conn currentPid now txResetOk).2.idle,
      c.healthy = true ∧ c.inTx = false := by
  unfold poolRelease
  by_cases hpid : st.ownerPid = currentPid
  · have hneq : (st.ownerPid != currentPid) = false := by simp [hpid]
    simp only [hneq, Bool.false_eq_true, ↓reduceIte]
    cases hret : isConnReturnable limits conn now txResetOk with
    | true =>
      by_cases hlt : st.inUse - 1 + st.idle.length < st.maxSize
      · simp only [Bool.true_and, decide_eq_true_eq, hlt, ↓reduceIte]
        unfold isConnReturnable at hret
        simp only [Bool.and_eq_true, Bool.not_eq_true'] at hret
        intro c hc
        cases hc with
        | head => exact ⟨hret.1.1, rfl⟩
        | tail _ htl => exact hclean c htl
      · simp only [Bool.true_and, decide_eq_true_eq, hlt, ↓reduceIte]
        exact hclean
    | false =>
      simp only [Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      exact hclean
  · have hneq : (st.ownerPid != currentPid) = true := bne_iff_ne.mpr hpid
    simp only [hneq, ↓reduceIte, poolAfterFork]
    intro c hc
    cases hc

/-! ### Part 3 Proofs: Fail-Open Read Safety & Circuit Breaker -/

theorem killSwitch_always_bypasses
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (op : OpKind) (nativeResult : NativeExecResult)
    (hoff : cfg.runtimeEnabled = false) :
    dispatchOutcome cfg b now op nativeResult = (.delegatedStockDirectly, b) := by
  unfold dispatchOutcome
  simp [hoff]

theorem open_breaker_bypasses_native
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (op : OpKind) (nativeResult : NativeExecResult)
    (hopen : isBreakerOpen b now = true) :
    dispatchOutcome cfg b now op nativeResult = (.delegatedStockDirectly, b) := by
  unfold dispatchOutcome
  cases hrun : cfg.runtimeEnabled with
  | false => simp
  | true => simp [hopen]

theorem failOpen_never_swallows_semantic_errors
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (op : OpKind) (kind : SemanticErrorKind)
    (henabled : cfg.runtimeEnabled = true)
    (hclosed : isBreakerOpen b now = false) :
    dispatchOutcome cfg b now op (.err (.SemanticUserOrDb kind))
      = (.propagatedError (.SemanticUserOrDb kind), b) := by
  unfold dispatchOutcome
  simp [henabled, hclosed]

theorem semantic_error_never_recovers_or_trips_breaker
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (op : OpKind) (kind : SemanticErrorKind) :
    (dispatchOutcome cfg b now op (.err (.SemanticUserOrDb kind))).1 ≠ .recoveredViaStockFallback
    ∧ (dispatchOutcome cfg b now op (.err (.SemanticUserOrDb kind))).2 = b := by
  unfold dispatchOutcome
  cases hrun : cfg.runtimeEnabled with
  | false => simp
  | true =>
    cases hopen : isBreakerOpen b now with
    | true => simp
    | false => simp

theorem failOpen_never_retries_writes
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (nativeResult : NativeExecResult) :
    (dispatchOutcome cfg b now .Write nativeResult).1 ≠ .recoveredViaStockFallback
    ∧ (cfg.runtimeEnabled = true → isBreakerOpen b now = false →
        ∀ cls, nativeResult = .err cls →
          (dispatchOutcome cfg b now .Write nativeResult).1 = .propagatedError cls) := by
  unfold dispatchOutcome
  cases hrun : cfg.runtimeEnabled with
  | false =>
    simp
  | true =>
    cases hopen : isBreakerOpen b now with
    | true =>
      simp
    | false =>
      cases nativeResult with
      | ok =>
        simp
      | err cls =>
        cases cls with
        | InternalEngine => simp
        | SemanticUserOrDb kind => simp

theorem failOpen_read_internal_recovers
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (henabled : cfg.runtimeEnabled = true)
    (hfailOpen : cfg.failOpen = true)
    (hclosed : isBreakerOpen b now = false) :
    let res := dispatchOutcome cfg b now .Read (.err .InternalEngine)
    res.1 = .recoveredViaStockFallback
    ∧ res.2.consecutiveErrors = b.consecutiveErrors + 1
    ∧ (b.consecutiveErrors + 1 ≥ b.threshold →
        res.2.closed = false
        ∧ res.2.openUntil = now + cfg.cooldownTicks
        ∧ (cfg.cooldownTicks > 0 → isBreakerOpen res.2 now = true)) := by
  unfold dispatchOutcome recordBreakerInternalError
  simp only [henabled, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hclosed, hfailOpen]
  by_cases htrip : b.consecutiveErrors + 1 ≥ b.threshold
  · simp only [htrip, ↓reduceIte]
    refine ⟨trivial, trivial, fun _ => ⟨trivial, trivial, ?_⟩⟩
    intro hcool
    unfold isBreakerOpen
    simp only [Bool.not_false, Bool.true_and, decide_eq_true_eq]
    omega
  · simp only [htrip, ↓reduceIte]
    exact ⟨trivial, trivial, False.elim⟩

theorem failOpen_disabled_propagates_read_internal_error
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (henabled : cfg.runtimeEnabled = true)
    (hnoFailOpen : cfg.failOpen = false)
    (hclosed : isBreakerOpen b now = false) :
    (dispatchOutcome cfg b now .Read (.err .InternalEngine)).1 = .propagatedError .InternalEngine := by
  unfold dispatchOutcome
  simp [henabled, hnoFailOpen, hclosed]

theorem breaker_closes_on_native_success_after_cooldown
    (cfg : DispatchConfig) (b : BreakerState) (now : Nat)
    (op : OpKind)
    (henabled : cfg.runtimeEnabled = true)
    (hpast : now ≥ b.openUntil) :
    let res := dispatchOutcome cfg b now op .ok
    res.1 = .nativeSucceeded
    ∧ res.2.closed = true
    ∧ res.2.openUntil = 0
    ∧ res.2.consecutiveErrors = 0 := by
  have hopen : isBreakerOpen b now = false := by
    unfold isBreakerOpen
    cases b.closed <;> simp [Nat.not_lt.mpr hpast]
  unfold dispatchOutcome recordBreakerSuccess
  simp [henabled, hopen]

end Stochelo.Wave22ProdReadiness
