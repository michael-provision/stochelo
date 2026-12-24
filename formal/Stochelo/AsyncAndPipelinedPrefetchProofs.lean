import Stochelo.AsyncAndPipelinedPrefetch

namespace Stochelo.AsyncAndPipelinedPrefetch

/-!
# Async Pool Routing & Pipelined Prefetch Proofs (`AsyncAndPipelinedPrefetchProofs.lean`)

20 complete machine-checked theorems covering async ORM pool routing and pipelined prefetch invariants
(standard axioms only):
1.  `pipelined_batch_equiv_sequential`
2.  `pipelined_batch_preserves_order`
3.  `pipelined_batch_atomic_error`
4.  `pipelined_batch_error_leaves_cache_unchanged`
5.  `pipelined_batch_rejects_write`
6.  `pipelined_batch_rejects_dependent`
7.  `pipelined_batch_requires_at_least_two`
8.  `pipelined_batch_rejects_duplicate_cache_keys`
9.  `write_breaks_pipeline_equiv`
10. `async_pool_iff_all_guards`
11. `in_atomic_routes_to_sync_to_async`
12. `autocommit_false_routes_to_sync_to_async`
13. `signals_route_to_sync_to_async`
14. `custom_override_routes_to_sync_to_async`
15. `debug_or_wrappers_route_to_sync_to_async`
16. `cascade_routes_to_sync_to_async`
17. `routed_read_always_matches_django_session`
18. `routed_write_always_matches_django_session`
19. `routed_write_inside_tx_preserves_rollback_isolation`
20. `unconditional_pool_breaks_tx_read_your_own_writes`
-/

/-! ### Part 1: Pipelined Multi-Lookup Prefetch Equivalence and Soundness -/

theorem pipelined_batch_equiv_sequential
    {S Res Err : Type}
    (s : S)
    (ops : List (PrefetchOp S Res Err))
    (hRO : ∀ op ∈ ops, readOnlyOpPreservesState op) :
    execPipelined s ops = execSeq s ops := by
  induction ops with
  | nil =>
    rfl
  | cons op rest ih =>
    have hOp : readOnlyOpPreservesState op := hRO op (by simp)
    have hRest : ∀ o ∈ rest, readOnlyOpPreservesState o := fun o ho => hRO o (by simp [ho])
    have ihRest := ih hRest
    unfold execPipelined execSeq at *
    simp only [List.map_cons, evalOnSnapshot, execSeqAux]
    cases hEval : op.eval s with
    | error e =>
      simp [collectPipelinedResults]
    | ok pair =>
      rcases pair with ⟨r, s'⟩
      have hs' : s' = s := hOp s r s' hEval
      subst hs'
      simp only [collectPipelinedResults]
      cases hAux : execSeqAux s' rest with
      | error e =>
        rw [hAux] at ihRest
        simp only [] at ihRest
        rw [ihRest]
      | ok resPair =>
        rcases resPair with ⟨rs, sFinal⟩
        rw [hAux] at ihRest
        simp only [] at ihRest
        rw [ihRest]

theorem pipelined_batch_preserves_order
    {S Res Err : Type}
    (s : S)
    (ops : List (PrefetchOp S Res Err))
    (f : PrefetchOp S Res Err → Res)
    (hOk : ∀ op ∈ ops, op.eval s = .ok (f op, s)) :
    execPipelined s ops = .ok (ops.map f) := by
  induction ops with
  | nil =>
    rfl
  | cons op rest ih =>
    have hHead : op.eval s = .ok (f op, s) := hOk op (by simp)
    have hTail : ∀ o ∈ rest, o.eval s = .ok (f o, s) := fun o ho => hOk o (by simp [ho])
    have ihTail := ih hTail
    unfold execPipelined at *
    simp only [List.map_cons, collectPipelinedResults, evalOnSnapshot, hHead, ihTail]

theorem pipelined_batch_atomic_error
    {S Res Err : Type}
    (s : S)
    (ops : List (PrefetchOp S Res Err))
    (hRO : ∀ op ∈ ops, readOnlyOpPreservesState op)
    (hHasErr : ∃ op ∈ ops, ∃ e, op.eval s = .error e) :
    (∀ rs, execPipelined s ops ≠ .ok rs) ∧ (∀ rs, execSeq s ops ≠ .ok rs) := by
  have hPipeNoOk : ∀ rs, execPipelined s ops ≠ .ok rs := by
    induction ops with
    | nil =>
      rcases hHasErr with ⟨_, hMem, _⟩
      cases hMem
    | cons op rest ih =>
      intro rs hEq
      unfold execPipelined at hEq
      simp only [List.map_cons, evalOnSnapshot] at hEq
      cases hHead : op.eval s with
      | error e =>
        simp [hHead, collectPipelinedResults] at hEq
      | ok pair =>
        simp only [hHead, collectPipelinedResults] at hEq
        cases hTail : collectPipelinedResults (rest.map (evalOnSnapshot s)) with
        | error e =>
          simp [hTail] at hEq
        | ok tailRs =>
          rcases hHasErr with ⟨badOp, hMem, eBad, hBadEval⟩
          rcases List.mem_cons.mp hMem with rfl | hInRest
          · rw [hHead] at hBadEval
            cases hBadEval
          · have hRestRO : ∀ o ∈ rest, readOnlyOpPreservesState o :=
              fun o ho => hRO o (by simp [ho])
            exact ih hRestRO ⟨badOp, hInRest, eBad, hBadEval⟩ tailRs hTail
  refine ⟨hPipeNoOk, ?_⟩
  intro rs hSeq
  rw [← pipelined_batch_equiv_sequential s ops hRO] at hSeq
  exact hPipeNoOk rs hSeq

theorem pipelined_batch_error_leaves_cache_unchanged
    {Res Err : Type}
    (existingCache : List (String × Res))
    (e : Err) :
    attachPrefetchBatch existingCache (.error e) = existingCache := by
  rfl

theorem pipelined_batch_rejects_write
    {S Res Err : Type}
    (ops : List (PrefetchOp S Res Err))
    (op : PrefetchOp S Res Err)
    (hMem : op ∈ ops)
    (hWrite : op.mode = .write) :
    isPipelinedBatchEligible ops = false := by
  unfold isPipelinedBatchEligible
  have hNotAll : ops.all isIndependentReadOnly = false := by
    rw [List.all_eq_false]
    refine ⟨op, hMem, ?_⟩
    simp [isIndependentReadOnly, hWrite]
  simp [hNotAll]

theorem pipelined_batch_rejects_dependent
    {S Res Err : Type}
    (ops : List (PrefetchOp S Res Err))
    (op : PrefetchOp S Res Err)
    (hMem : op ∈ ops)
    (hDep : op.dep = .dependent) :
    isPipelinedBatchEligible ops = false := by
  unfold isPipelinedBatchEligible
  have hNotAll : ops.all isIndependentReadOnly = false := by
    rw [List.all_eq_false]
    refine ⟨op, hMem, ?_⟩
    simp [isIndependentReadOnly, hDep]
  simp [hNotAll]

theorem pipelined_batch_requires_at_least_two
    {S Res Err : Type}
    (ops : List (PrefetchOp S Res Err))
    (hSmall : ops.length < 2) :
    isPipelinedBatchEligible ops = false := by
  unfold isPipelinedBatchEligible
  have hNotGe : ¬(ops.length ≥ 2) := by omega
  simp [hNotGe]

theorem pipelined_batch_rejects_duplicate_cache_keys
    {S Res Err : Type}
    (op1 op2 : PrefetchOp S Res Err)
    (hSameKey : op1.cacheKey = op2.cacheKey) :
    isPipelinedBatchEligible [op1, op2] = false := by
  unfold isPipelinedBatchEligible
  simp [allDistinctKeys, hSameKey]

theorem write_breaks_pipeline_equiv :
    ∃ (s : Nat) (ops : List (PrefetchOp Nat Nat Unit)),
      execPipelined s ops ≠ execSeq s ops := by
  let writeOp : PrefetchOp Nat Nat Unit :=
    { mode := .write
      dep := .independent
      cacheKey := "mutate"
      eval := fun n => .ok (n, n + 1) }
  let readOp : PrefetchOp Nat Nat Unit :=
    { mode := .readOnly
      dep := .independent
      cacheKey := "read"
      eval := fun n => .ok (n, n) }
  refine ⟨0, [writeOp, readOp], ?_⟩
  intro hEq
  have hEval : (Except.ok [0, 0] : Except Unit (List Nat)) = Except.ok [0, 1] := hEq
  injection hEval with hList
  have h1 : (0 : Nat) = 1 := by
    have hTail := List.cons.inj hList
    exact (List.cons.inj hTail.2).1
  exact Nat.zero_ne_one h1

/-! ### Part 2: Async ORM Pool Routing and Transaction Isolation Proofs -/

theorem async_pool_iff_all_guards (req : AsyncOrmRouteRequest) :
    routeAsyncOrm req = .asyncPool ↔
      req.directDriverEnabled = true ∧
      req.isPostgres = true ∧
      req.autocommit = true ∧
      req.inAtomic = false ∧
      req.hasSignals = false ∧
      req.customOverride = false ∧
      req.debugLogged = false ∧
      req.hasExecuteWrappers = false ∧
      req.requiresCascade = false ∧
      req.supportedParamsAndTypes = true := by
  cases req with
  | mk d p a ia sig ov dbg wrp cas sup =>
    cases d <;> cases p <;> cases a <;> cases ia <;> cases sig <;>
      cases ov <;> cases dbg <;> cases wrp <;> cases cas <;> cases sup <;>
      simp [routeAsyncOrm]

theorem in_atomic_routes_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hAtomic : req.inAtomic = true) :
    routeAsyncOrm req = .syncToAsync := by
  simp [routeAsyncOrm, hAtomic]

theorem autocommit_false_routes_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hNoAuto : req.autocommit = false) :
    routeAsyncOrm req = .syncToAsync := by
  simp [routeAsyncOrm, hNoAuto]

theorem signals_route_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hSig : req.hasSignals = true) :
    routeAsyncOrm req = .syncToAsync := by
  simp [routeAsyncOrm, hSig]

theorem custom_override_routes_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hCustom : req.customOverride = true) :
    routeAsyncOrm req = .syncToAsync := by
  simp [routeAsyncOrm, hCustom]

theorem debug_or_wrappers_route_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hObs : req.debugLogged = true ∨ req.hasExecuteWrappers = true) :
    routeAsyncOrm req = .syncToAsync := by
  rcases hObs with hDbg | hWrp
  · simp [routeAsyncOrm, hDbg]
  · simp [routeAsyncOrm, hWrp]

theorem cascade_routes_to_sync_to_async
    (req : AsyncOrmRouteRequest)
    (hCas : req.requiresCascade = true) :
    routeAsyncOrm req = .syncToAsync := by
  simp [routeAsyncOrm, hCas]

theorem routed_read_always_matches_django_session
    (req : AsyncOrmRouteRequest)
    (st : Stochelo.UnifiedSessionState)
    (hWF : Stochelo.unifiedSessionWellFormed st)
    (hMatch : requestMatchesSession req st) :
    observeRoutedRead (routeAsyncOrm req) st = Stochelo.observeUnifiedDjango st := by
  cases hTx : st.inTransaction with
  | true =>
    rcases hMatch hTx with hAtomic | hNoAuto
    · rw [in_atomic_routes_to_sync_to_async req hAtomic]
      rfl
    · rw [autocommit_false_routes_to_sync_to_async req hNoAuto]
      rfl
  | false =>
    have hEq : st.active = st.committed := (hWF hTx).1
    cases hRoute : routeAsyncOrm req with
    | asyncPool =>
      simp [observeRoutedRead, observePoolConnection, Stochelo.observeUnifiedDjango, hEq]
    | syncToAsync =>
      rfl

theorem routed_write_always_matches_django_session
    (req : AsyncOrmRouteRequest)
    (st : Stochelo.UnifiedSessionState)
    (hMatch : requestMatchesSession req st)
    (newRows : List Stochelo.Row) :
    applyRoutedWrite (routeAsyncOrm req) st newRows =
      Stochelo.applyUnifiedWrite st newRows := by
  cases hTx : st.inTransaction with
  | true =>
    rcases hMatch hTx with hAtomic | hNoAuto
    · rw [in_atomic_routes_to_sync_to_async req hAtomic]
      rfl
    · rw [autocommit_false_routes_to_sync_to_async req hNoAuto]
      rfl
  | false =>
    cases hRoute : routeAsyncOrm req with
    | asyncPool =>
      simp [applyRoutedWrite, Stochelo.applyUnifiedWrite, hTx]
    | syncToAsync =>
      rfl

theorem routed_write_inside_tx_preserves_rollback_isolation
    (req : AsyncOrmRouteRequest)
    (st : Stochelo.UnifiedSessionState)
    (hTx : st.inTransaction = true)
    (hMatch : requestMatchesSession req st)
    (newRows : List Stochelo.Row) :
    let stAfterWrite := applyRoutedWrite (routeAsyncOrm req) st newRows
    let stAfterRollback := Stochelo.rollbackUnifiedTx stAfterWrite
    stAfterRollback.committed = st.committed ∧
      stAfterRollback.active = st.committed ∧
      stAfterRollback.inTransaction = false := by
  have hRoute : routeAsyncOrm req = .syncToAsync := by
    rcases hMatch hTx with hAtomic | hNoAuto
    · exact in_atomic_routes_to_sync_to_async req hAtomic
    · exact autocommit_false_routes_to_sync_to_async req hNoAuto
  simp [hRoute, applyRoutedWrite, Stochelo.applyUnifiedWrite, Stochelo.rollbackUnifiedTx, hTx]

theorem unconditional_pool_breaks_tx_read_your_own_writes :
    ∃ (st : Stochelo.UnifiedSessionState) (newRows : List Stochelo.Row),
      observePoolConnection (Stochelo.applyUnifiedWrite (Stochelo.beginUnifiedTx st) newRows) ≠
        Stochelo.observeUnifiedDjango (Stochelo.applyUnifiedWrite (Stochelo.beginUnifiedTx st) newRows) := by
  let r0 : Stochelo.Row := fun _ => Stochelo.Val.int 1
  let r1 : Stochelo.Row := fun _ => Stochelo.Val.int 2
  let st0 : Stochelo.UnifiedSessionState :=
    { committed := [r0], active := [r0], inTransaction := false, savepoints := [] }
  refine ⟨st0, [r0, r1], ?_⟩
  intro hEq
  have hLen := congrArg List.length hEq
  simp [observePoolConnection, Stochelo.observeUnifiedDjango,
    Stochelo.applyUnifiedWrite, Stochelo.beginUnifiedTx, st0] at hLen

#print axioms pipelined_batch_equiv_sequential
#print axioms pipelined_batch_preserves_order
#print axioms pipelined_batch_atomic_error
#print axioms pipelined_batch_error_leaves_cache_unchanged
#print axioms pipelined_batch_rejects_write
#print axioms pipelined_batch_rejects_dependent
#print axioms pipelined_batch_requires_at_least_two
#print axioms pipelined_batch_rejects_duplicate_cache_keys
#print axioms write_breaks_pipeline_equiv
#print axioms async_pool_iff_all_guards
#print axioms in_atomic_routes_to_sync_to_async
#print axioms autocommit_false_routes_to_sync_to_async
#print axioms signals_route_to_sync_to_async
#print axioms custom_override_routes_to_sync_to_async
#print axioms debug_or_wrappers_route_to_sync_to_async
#print axioms cascade_routes_to_sync_to_async
#print axioms routed_read_always_matches_django_session
#print axioms routed_write_always_matches_django_session
#print axioms routed_write_inside_tx_preserves_rollback_isolation
#print axioms unconditional_pool_breaks_tx_read_your_own_writes

end Stochelo.AsyncAndPipelinedPrefetch
