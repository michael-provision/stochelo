import Stochelo.WireWritesPipeline

namespace Stochelo

/-!
# Direct-Wire Writes & Savepoint Pipelining Proofs (`WireWritesPipelineProofs.lean`)

24 machine-checked theorems covering direct-wire writes, fast create, and savepoint pipelining invariants (complete proofs,
standard axioms only):
1.  `pgEmptySavepoint_elision_equiv`
2.  `pgEmptySavepoint_elision_queue_unchanged`
3.  `pgQueueSavepoint_refines_eager`
4.  `pgQueueSavepointCommit_refines_eager`
5.  `pgExecQueryPipelined_flushes_strictly_before_query`
6.  `pgExecQueryPipelined_error_leaves_pending_empty`
7.  `pgLocalSavepointRollback_preserves_sid_and_refines_eager`
8.  `pgOutOfOrderRelease_refuses_local_rollback_and_flushes`
9.  `pgOuterRollback_discards_pending_and_refines_eager`
10. `pgDebugCursor_flushes_before_capture`
11. `directWireWrite_falls_back_on_debug_or_logged`
12. `directWireWrite_falls_back_on_execute_wrappers`
13. `directWireWrite_falls_back_on_needs_rollback`
14. `directWireWrite_preserves_rowcount_and_errors`
15. `returningWireRows_no_double_conversion`
16. `sqliteConvertCache_hit_equiv_fresh`
17. `sqliteConvertCache_preserves_soundness_and_bound`
18. `fastCreate_bypasses_when_pre_or_post_init_present`
19. `fastCreate_direct_extract_requires_no_presave`
20. `fastCreate_instance_only_allowed_with_presave`
21. `fastCreate_invalid_kwarg_zero_callable_side_effects`
22. `fastCreate_callable_defaults_fresh_across_calls`
23. `fastCreate_fk_obj_populates_attname_and_fields_cache`
24. `fastCreate_equiv_django_init_and_extract`
-/

/-! ### Helper Lemmas for PostgreSQL Savepoint Pipelining -/

private theorem foldl_pgServerApplyControl_preserves_inTx
    (s : PgServerState) (ops : List PgControlOp) :
    (ops.foldl pgServerApplyControl s).inTx = s.inTx := by
  induction ops generalizing s with
  | nil => rfl
  | cons op rest ih =>
    simp only [List.foldl_cons]
    rw [ih]
    unfold pgServerApplyControl
    cases h : (!s.inTx || s.aborted) with
    | true => simp
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      cases op with
      | savepoint _ => rfl
      | release sid =>
        cases hDrop : dropThroughSavepoint sid s.savepoints <;> simp [hDrop]

private theorem foldl_pgServerApplyControl_not_inTx_or_aborted
    (s : PgServerState) (op : PgControlOp)
    (hBad : (!s.inTx || s.aborted) = true) :
    pgServerApplyControl s op = { s with errorCount := s.errorCount + 1 } := by
  unfold pgServerApplyControl
  simp [hBad]

private theorem pgServerApplyControl_savepoint_then_release_noop
    (s : PgServerState) (sid : String) :
    pgServerApplyControl (pgServerApplyControl s (.savepoint sid)) (.release sid) =
      if !s.inTx || s.aborted then
        { s with errorCount := s.errorCount + 2 }
      else
        s := by
  unfold pgServerApplyControl
  cases h : (!s.inTx || s.aborted) with
  | true =>
    simp [h]
  | false =>
    simp [h, dropThroughSavepoint]

private theorem pgServerApplyControl_inTx_preserved_when_no_release
    (s : PgServerState) (ops : List PgControlOp)
    (hTx : s.inTx = true) (hNotAb : s.aborted = false)
    (hNoRel : pgHasRelease ops = false) :
    (ops.foldl pgServerApplyControl s).inTx = true ∧
    (ops.foldl pgServerApplyControl s).aborted = false := by
  induction ops generalizing s with
  | nil => exact ⟨hTx, hNotAb⟩
  | cons op rest ih =>
    unfold pgHasRelease at hNoRel
    simp only [List.any_cons, Bool.or_eq_false_iff] at hNoRel
    rcases hNoRel with ⟨hOp, hRest⟩
    cases op with
    | release _ => simp at hOp
    | savepoint sid =>
      simp only [List.foldl_cons]
      have hStep : pgServerApplyControl s (.savepoint sid) =
          { s with savepoints := sid :: s.savepoints } := by
        unfold pgServerApplyControl
        simp [hTx, hNotAb]
      rw [hStep]
      exact ih { s with savepoints := sid :: s.savepoints } hTx hNotAb hRest

private theorem keepFromSavepoint_push_savepoints_aux
    (sid : String) (s : PgServerState) (ops : List PgControlOp)
    (hTx : s.inTx = true) (hNotAb : s.aborted = false)
    (hNoRel : pgHasRelease ops = false)
    (hNotInOps : ops.all (fun op => match op with | .savepoint x => x != sid | .release _ => false) = true) :
    keepFromSavepoint sid (ops.foldl pgServerApplyControl s).savepoints =
      keepFromSavepoint sid s.savepoints := by
  induction ops generalizing s with
  | nil => rfl
  | cons op rest ih =>
    unfold pgHasRelease at hNoRel
    simp only [List.any_cons, Bool.or_eq_false_iff] at hNoRel
    simp only [List.all_cons, Bool.and_eq_true] at hNotInOps
    rcases hNoRel with ⟨hOp, hRestNoRel⟩
    rcases hNotInOps with ⟨hOpNe, hRestNe⟩
    cases op with
    | release _ => simp at hOp
    | savepoint x =>
      simp only [List.foldl_cons]
      have hStep : pgServerApplyControl s (.savepoint x) =
          { s with savepoints := x :: s.savepoints } := by
        unfold pgServerApplyControl
        simp [hTx, hNotAb]
      rw [hStep]
      rw [ih { s with savepoints := x :: s.savepoints } hTx hNotAb hRestNoRel hRestNe]
      have hx : (x == sid) = false := by
        simpa using hOpNe
      simp [keepFromSavepoint, hx]

private theorem keepFromSavepoint_push_savepoints
    (sid : String) (s : PgServerState) (ops : List PgControlOp)
    (hTx : s.inTx = true) (hNotAb : s.aborted = false)
    (hNoRel : pgHasRelease ops = false)
    (hHead : s.savepoints = sid :: tail)
    (hNotInOps : ops.all (fun op => match op with | .savepoint x => x != sid | .release _ => false) = true) :
    keepFromSavepoint sid (ops.foldl pgServerApplyControl s).savepoints = some (sid :: tail) := by
  rw [keepFromSavepoint_push_savepoints_aux sid s ops hTx hNotAb hNoRel hNotInOps, hHead]
  simp [keepFromSavepoint]

private theorem pgSplitLastSavepointRev_spec
    (sid : String) (revOps : List PgControlOp) (pref suff : List PgControlOp)
    (hSplit : pgSplitLastSavepointRev sid revOps = some (pref, suff)) :
    revOps.reverse = pref ++ suff ∧
    (∃ init, pref = init ++ [.savepoint sid]) ∧
    suff.all (fun op => match op with | .savepoint x => x != sid | .release _ => true) = true := by
  induction revOps generalizing pref suff with
  | nil =>
    simp [pgSplitLastSavepointRev] at hSplit
  | cons op revRest ih =>
    cases op with
    | savepoint s =>
      unfold pgSplitLastSavepointRev at hSplit
      dsimp only at hSplit
      cases hEq : (s == sid) with
      | true =>
        simp only [hEq, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hSplit
        rcases hSplit with ⟨rfl, rfl⟩
        have hs : s = sid := eq_of_beq hEq
        subst hs
        refine ⟨by simp, ⟨revRest.reverse, by simp⟩, by simp⟩
      | false =>
        simp only [hEq, Bool.false_eq_true, ↓reduceIte] at hSplit
        cases hRec : pgSplitLastSavepointRev sid revRest with
        | none =>
          simp [hRec] at hSplit
        | some pair =>
          rcases pair with ⟨p0, s0⟩
          simp only [hRec, Option.some.injEq, Prod.mk.injEq] at hSplit
          rcases hSplit with ⟨rfl, rfl⟩
          rcases ih p0 s0 hRec with ⟨hApp, hPref, hSuff⟩
          refine ⟨?_, hPref, ?_⟩
          · simp [hApp, List.append_assoc]
          · simp [List.all_append, hSuff]
            intro h
            subst h
            simp at hEq
    | release r =>
      unfold pgSplitLastSavepointRev at hSplit
      dsimp only at hSplit
      cases hRec : pgSplitLastSavepointRev sid revRest with
      | none =>
        simp [hRec] at hSplit
      | some pair =>
        rcases pair with ⟨p0, s0⟩
        simp only [hRec, Option.some.injEq, Prod.mk.injEq] at hSplit
        rcases hSplit with ⟨rfl, rfl⟩
        rcases ih p0 s0 hRec with ⟨hApp, hPref, hSuff⟩
        refine ⟨?_, hPref, ?_⟩
        · simp [hApp, List.append_assoc]
        · simp [List.all_append, hSuff]

/-! ### Part 1: PostgreSQL Savepoint Pipelining Theorems (1-10) -/

-- Theorem 1: Empty savepoint elision (`SAVEPOINT s; RELEASE SAVEPOINT s` with no intervening SQL)
-- preserves the exact materialized PostgreSQL server state when the transaction is active and clean.
theorem pgEmptySavepoint_elision_equiv
    (ps : PgPipelineState) (sid : String)
    (hTx : ps.server.inTx = true)
    (hNotAb : ps.server.aborted = false) :
    materialize (pgQueueSavepointCommit (pgQueueSavepoint ps sid) sid) = materialize ps := by
  unfold pgQueueSavepoint pgQueueSavepointCommit pgTryElideCommit
  simp only [hTx, hNotAb, Bool.not_false, Bool.and_self, ↓reduceIte, List.reverse_append,
    List.reverse_cons, List.reverse_nil, List.nil_append, List.cons_append, beq_self_eq_true,
    List.reverse_reverse]

-- Theorem 2: Empty savepoint elision leaves `pending` unchanged (zero queued network statements).
theorem pgEmptySavepoint_elision_queue_unchanged
    (ps : PgPipelineState) (sid : String)
    (hTx : ps.server.inTx = true)
    (hNotAb : ps.server.aborted = false) :
    (pgQueueSavepointCommit (pgQueueSavepoint ps sid) sid).pending = ps.pending := by
  unfold pgQueueSavepoint pgQueueSavepointCommit pgTryElideCommit
  simp only [hTx, hNotAb, Bool.not_false, Bool.and_self, ↓reduceIte, List.reverse_append,
    List.reverse_cons, List.reverse_nil, List.nil_append, List.cons_append, beq_self_eq_true,
    List.reverse_reverse]

-- Theorem 3: Queuing `SAVEPOINT sid` refines eager PostgreSQL `SAVEPOINT sid` execution.
theorem pgQueueSavepoint_refines_eager
    (ps : PgPipelineState) (sid : String) :
    materialize (pgQueueSavepoint ps sid) =
      pgServerApplyControl (materialize ps) (.savepoint sid) := by
  unfold pgQueueSavepoint materialize pgFlushPending
  cases h : (ps.server.inTx && !ps.server.aborted) with
  | true =>
    simp [List.foldl_append]
  | false =>
    simp

-- Theorem 4: Queuing `RELEASE SAVEPOINT sid` (with elision) refines eager PostgreSQL execution
-- whenever the pending queue contains no prior error that aborted the transaction.
theorem pgQueueSavepointCommit_refines_eager
    (ps : PgPipelineState) (sid : String)
    (hClean : (materialize ps).aborted = false) :
    materialize (pgQueueSavepointCommit ps sid) =
      pgServerApplyControl (materialize ps) (.release sid) := by
  unfold pgQueueSavepointCommit
  cases hActive : (ps.server.inTx && !ps.server.aborted) with
  | false =>
    simp [materialize, pgFlushPending]
  | true =>
    simp only [↓reduceIte]
    cases hElide : pgTryElideCommit ps.pending sid with
    | none =>
      simp [materialize, pgFlushPending, List.foldl_append]
    | some elided =>
      unfold pgTryElideCommit at hElide
      cases hRev : ps.pending.reverse with
      | nil => simp [hRev] at hElide
      | cons lastOp revRest =>
        cases lastOp with
        | release _ => simp [hRev] at hElide
        | savepoint lastSid =>
          simp only [hRev] at hElide
          cases hEq : (lastSid == sid) with
          | false => simp [hEq] at hElide
          | true =>
            simp only [hEq, ↓reduceIte, Option.some.injEq] at hElide
            subst hElide
            have hs : lastSid = sid := eq_of_beq hEq
            subst lastSid
            have hPend : ps.pending = revRest.reverse ++ [.savepoint sid] := by
              have := congrArg List.reverse hRev
              simpa using this
            have hTx : ps.server.inTx = true := (Bool.and_eq_true _ _).mp hActive |>.1
            unfold materialize pgFlushPending at hClean ⊢
            simp only [hPend, List.foldl_append, List.foldl_cons, List.foldl_nil] at hClean ⊢
            generalize hSt0Eq : revRest.reverse.foldl pgServerApplyControl ps.server = st0 at hClean ⊢
            have hSt0Tx : st0.inTx = true := by
              rw [← hSt0Eq, foldl_pgServerApplyControl_preserves_inTx, hTx]
            have hSt0NotAb : st0.aborted = false := by
              cases hAb : st0.aborted with
              | false => rfl
              | true =>
                have hBad : (!st0.inTx || st0.aborted) = true := by simp [hAb]
                rw [foldl_pgServerApplyControl_not_inTx_or_aborted st0 (.savepoint sid) hBad] at hClean
                simp [hAb] at hClean
            rw [pgServerApplyControl_savepoint_then_release_noop st0 sid]
            simp [hSt0Tx, hSt0NotAb]

-- Theorem 5: Pipelined query execution flushes `pending` strictly before executing the SQL query.
theorem pgExecQueryPipelined_flushes_strictly_before_query
    (ps : PgPipelineState) (sql : String) (fails : Bool) :
    (pgExecQueryPipelined ps sql fails).pending = [] ∧
    (pgExecQueryPipelined ps sql fails).server =
      pgServerExecQuery (materialize ps) sql fails := by
  exact ⟨rfl, rfl⟩

-- Theorem 6: Any SQL failure leaves `pending = []` and marks the active transaction aborted,
-- so a subsequent `ROLLBACK TO SAVEPOINT` never runs un-flushed `RELEASE` ops in an aborted tx.
theorem pgExecQueryPipelined_error_leaves_pending_empty
    (ps : PgPipelineState) (sql : String)
    (hTx : ps.server.inTx = true) :
    (pgExecQueryPipelined ps sql true).pending = [] ∧
    (pgExecQueryPipelined ps sql true).server.aborted = true := by
  constructor
  · rfl
  · unfold pgExecQueryPipelined pgFlushPending pgServerExecQuery
    dsimp only
    have hFlushedTx : (ps.pending.foldl pgServerApplyControl ps.server).inTx = true := by
      rw [foldl_pgServerApplyControl_preserves_inTx, hTx]
    cases hAb : (ps.pending.foldl pgServerApplyControl ps.server).aborted with
    | true => simp [hFlushedTx]
    | false => simp [hFlushedTx]

-- Theorem 7: When `sid` is in `pending` with only savepoints after it, local rollback preserves `sid`
-- at the tail of `pending` and refines eager PostgreSQL `ROLLBACK TO SAVEPOINT sid`.
theorem pgLocalSavepointRollback_preserves_sid_and_refines_eager
    (ps : PgPipelineState) (sid : String)
    (prefixIncl suffix : List PgControlOp)
    (hTx : ps.server.inTx = true)
    (hNotAb : ps.server.aborted = false)
    (hSplit : pgSplitLastSavepoint ps.pending sid = some (prefixIncl, suffix))
    (hNoRel : pgHasRelease suffix = false)
    (hPrefixClean : (prefixIncl.foldl pgServerApplyControl ps.server).aborted = false) :
    (pgExecSavepointRollback ps sid).pending = prefixIncl ∧
    materialize (pgExecSavepointRollback ps sid) =
      pgServerRollbackTo (materialize ps) sid := by
  have hSpec := pgSplitLastSavepointRev_spec sid ps.pending.reverse prefixIncl suffix hSplit
  rcases hSpec with ⟨hEqPend, ⟨init, hPrefEq⟩, hSuffAll⟩
  rw [List.reverse_reverse] at hEqPend
  have hExec : pgExecSavepointRollback ps sid = { ps with pending := prefixIncl } := by
    unfold pgExecSavepointRollback
    simp [hTx, hNotAb, hSplit, hNoRel]
  refine ⟨by rw [hExec], ?_⟩
  rw [hExec]
  unfold materialize pgFlushPending
  dsimp only
  rw [hEqPend, List.foldl_append]
  have hPrefHead : ∃ tail, (prefixIncl.foldl pgServerApplyControl ps.server).savepoints = sid :: tail := by
    have hInitTx : (init.foldl pgServerApplyControl ps.server).inTx = true := by
      rw [foldl_pgServerApplyControl_preserves_inTx, hTx]
    have hInitNotAb : (init.foldl pgServerApplyControl ps.server).aborted = false := by
      cases hAb : (init.foldl pgServerApplyControl ps.server).aborted with
      | false => rfl
      | true =>
        have hBad :
            (!(init.foldl pgServerApplyControl ps.server).inTx ||
              (init.foldl pgServerApplyControl ps.server).aborted) = true := by
          simp [hAb]
        have hEqAb :
            (prefixIncl.foldl pgServerApplyControl ps.server).aborted =
              (init.foldl pgServerApplyControl ps.server).aborted := by
          rw [hPrefEq, List.foldl_append, List.foldl_cons, List.foldl_nil,
            foldl_pgServerApplyControl_not_inTx_or_aborted _ (.savepoint sid) hBad]
        rw [hPrefixClean] at hEqAb
        rw [hAb] at hEqAb
        cases hEqAb
    refine ⟨(init.foldl pgServerApplyControl ps.server).savepoints, ?_⟩
    rw [hPrefEq, List.foldl_append, List.foldl_cons, List.foldl_nil]
    generalize init.foldl pgServerApplyControl ps.server = stInit at hInitTx hInitNotAb ⊢
    unfold pgServerApplyControl
    simp [hInitTx, hInitNotAb]
  generalize hStPrefEq : prefixIncl.foldl pgServerApplyControl ps.server = stPref at hPrefixClean hPrefHead ⊢
  have hPrefTx : stPref.inTx = true := by
    rw [← hStPrefEq, foldl_pgServerApplyControl_preserves_inTx, hTx]
  rcases hPrefHead with ⟨tail, hHead⟩
  have hSuffNe : suffix.all (fun op => match op with | .savepoint x => x != sid | .release _ => false) = true := by
    rw [List.all_eq_true] at hSuffAll ⊢
    intro op hMem
    have h1 := hSuffAll op hMem
    cases op with
    | savepoint x => exact h1
    | release r =>
      unfold pgHasRelease at hNoRel
      rw [List.any_eq_false] at hNoRel
      have hContra := hNoRel (.release r) hMem
      simp at hContra
  have hKeep := keepFromSavepoint_push_savepoints sid stPref suffix hPrefTx hPrefixClean hNoRel hHead hSuffNe
  have hFinalTx : (suffix.foldl pgServerApplyControl stPref).inTx = true := by
    rw [foldl_pgServerApplyControl_preserves_inTx, hPrefTx]
  have hFinalExec : (suffix.foldl pgServerApplyControl stPref).executed = stPref.executed ∧
      (suffix.foldl pgServerApplyControl stPref).errorCount = stPref.errorCount := by
    have hAux : ∀ (st : PgServerState) (ops : List PgControlOp),
        st.inTx = true → st.aborted = false → pgHasRelease ops = false →
        (ops.foldl pgServerApplyControl st).executed = st.executed ∧
        (ops.foldl pgServerApplyControl st).errorCount = st.errorCount := by
      intro st ops
      induction ops generalizing st with
      | nil => intro _ _ _; exact ⟨rfl, rfl⟩
      | cons op rest ih =>
        intro ht ha hnr
        unfold pgHasRelease at hnr
        simp only [List.any_cons, Bool.or_eq_false_iff] at hnr
        cases op with
        | release _ => simp at hnr
        | savepoint x =>
          simp only [List.foldl_cons]
          have hSt : pgServerApplyControl st (.savepoint x) =
              { st with savepoints := x :: st.savepoints } := by
            unfold pgServerApplyControl
            simp [ht, ha]
          rw [hSt]
          exact ih { st with savepoints := x :: st.savepoints } ht ha hnr.2
    exact hAux stPref suffix hPrefTx hPrefixClean hNoRel
  unfold pgServerRollbackTo
  simp only [hFinalTx, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hKeep]
  cases stPref
  simp only [PgServerState.mk.injEq] at hHead hFinalExec hPrefTx hPrefixClean ⊢
  exact ⟨hPrefTx, hPrefixClean, hHead, hFinalExec.1.symm, hFinalExec.2.symm⟩

-- Theorem 8: If an out-of-order `RELEASE` sits after `SAVEPOINT sid` in `pending`,
-- `pgExecSavepointRollback` refuses local truncation, flushes `pending`, and delegates to PostgreSQL.
theorem pgOutOfOrderRelease_refuses_local_rollback_and_flushes
    (ps : PgPipelineState) (sid : String)
    (prefixIncl suffix : List PgControlOp)
    (hTx : ps.server.inTx = true)
    (hNotAb : ps.server.aborted = false)
    (hSplit : pgSplitLastSavepoint ps.pending sid = some (prefixIncl, suffix))
    (hHasRel : pgHasRelease suffix = true) :
    (pgExecSavepointRollback ps sid).pending = [] ∧
    (pgExecSavepointRollback ps sid).server = pgServerRollbackTo (materialize ps) sid := by
  unfold pgExecSavepointRollback materialize
  simp [hTx, hNotAb, hSplit, hHasRel]

-- Theorem 9: Outer `ROLLBACK` safely discards all queued savepoint ops without sending them.
theorem pgOuterRollback_discards_pending_and_refines_eager
    (ps : PgPipelineState)
    (hNoErr : (materialize ps).errorCount = ps.server.errorCount) :
    (pgExecRollback ps).pending = [] ∧
    materialize (pgExecRollback ps) = pgServerRollback (materialize ps) := by
  constructor
  · rfl
  · unfold pgExecRollback materialize pgFlushPending pgServerRollback
    dsimp only
    have hExec : (ps.pending.foldl pgServerApplyControl ps.server).executed = ps.server.executed := by
      have hAux : ∀ (st : PgServerState) (ops : List PgControlOp),
          (ops.foldl pgServerApplyControl st).executed = st.executed := by
        intro st ops
        induction ops generalizing st with
        | nil => rfl
        | cons op rest ih =>
          simp only [List.foldl_cons]
          rw [ih]
          unfold pgServerApplyControl
          cases hBad : (!st.inTx || st.aborted) with
          | true => simp
          | false =>
            simp only [Bool.false_eq_true, ↓reduceIte]
            cases op with
            | savepoint _ => simp
            | release s => cases hDrop : dropThroughSavepoint s st.savepoints <;> simp [hDrop]
      exact hAux ps.server ps.pending
    unfold materialize pgFlushPending at hNoErr
    dsimp only at hNoErr
    simp [hExec, hNoErr]

-- Theorem 10: Entering a debug/wrapper cursor flushes all pending savepoints before capturing SQL.
theorem pgDebugCursor_flushes_before_capture
    (ps : PgPipelineState) (sql : String) (fails : Bool) :
    (pgExecDebugCursor ps sql fails).pending = [] ∧
    (pgExecDebugCursor ps sql fails).server = pgServerExecQuery (materialize ps) sql fails := by
  exact ⟨rfl, rfl⟩

/-! ### Part 2: Direct-Wire Write Routing & SQLite Query Cache Theorems (11-17) -/

-- Theorem 11: Direct-wire write routing always falls back to cursor when debug/query logging is active.
theorem directWireWrite_falls_back_on_debug_or_logged
    (g : WireWriteGuard) (hDbg : g.debugOrLogged = true) :
    canRouteDirectWireWrite g = false := by
  unfold canRouteDirectWireWrite
  simp [hDbg]

-- Theorem 12: Direct-wire write routing always falls back when `execute_wrappers` are active.
theorem directWireWrite_falls_back_on_execute_wrappers
    (g : WireWriteGuard) (hWrap : g.hasExecuteWrappers = true) :
    canRouteDirectWireWrite g = false := by
  unfold canRouteDirectWireWrite
  simp [hWrap]

-- Theorem 13: Direct-wire write routing always falls back when `needs_rollback` is set.
theorem directWireWrite_falls_back_on_needs_rollback
    (g : WireWriteGuard) (hRb : g.needsRollback = true) :
    canRouteDirectWireWrite g = false := by
  unfold canRouteDirectWireWrite
  simp [hRb]

-- Theorem 14: When direct-wire write and cursor share DB semantics, `execWireOrCursorWrite`
-- preserves exact rowcount, returning rows, and DB errors under every guard configuration.
theorem directWireWrite_preserves_rowcount_and_errors
    (g : WireWriteGuard)
    (wireExec cursorExec : Unit → WriteOutcome)
    (hEquiv : wireExec () = cursorExec ()) :
    execWireOrCursorWrite g wireExec cursorExec = cursorExec () := by
  unfold execWireOrCursorWrite
  cases canRouteDirectWireWrite g with
  | true => exact hEquiv
  | false => rfl

-- Theorem 15: Wire-coerced returning rows are NOT double-converted, matching cursor rows converted once.
theorem returningWireRows_no_double_conversion
    (rawRows : List Nat) (convert : Nat → Nat) :
    finalizeReturningRows true (rawRows.map convert) convert =
      finalizeReturningRows false rawRows convert := by
  rfl

-- Theorem 16: Under cache soundness, `lookupOrRewrite` always returns the exact fresh SQL conversion.
theorem sqliteConvertCache_hit_equiv_fresh
    (c : BoundedSqlCache) (rewrite : String → String) (sql : String)
    (hSound : c.sound rewrite) :
    (lookupOrRewrite c rewrite sql).1 = rewrite sql := by
  unfold lookupOrRewrite cacheLookup
  cases hFind : c.entries.find? (fun kv => kv.1 == sql) with
  | none => rfl
  | some kv =>
    have hMem : kv ∈ c.entries := List.mem_of_find?_eq_some hFind
    have hPred := List.find?_some hFind
    have hKey : kv.1 = sql := eq_of_beq hPred
    rw [← hKey]
    exact hSound kv hMem

-- Theorem 17: Updating `BoundedSqlCache` preserves cache soundness and enforces `entries.length ≤ cap`.
theorem sqliteConvertCache_preserves_soundness_and_bound
    (c : BoundedSqlCache) (rewrite : String → String) (sql : String)
    (hSound : c.sound rewrite)
    (hBound : c.entries.length ≤ c.cap) :
    (lookupOrRewrite c rewrite sql).2.sound rewrite ∧
    (lookupOrRewrite c rewrite sql).2.entries.length ≤ (lookupOrRewrite c rewrite sql).2.cap := by
  unfold lookupOrRewrite
  cases hLook : cacheLookup c.entries sql with
  | some hit =>
    exact ⟨hSound, hBound⟩
  | none =>
    dsimp only
    cases hZero : (c.cap == 0) with
    | true =>
      have hCap0 : c.cap = 0 := eq_of_beq hZero
      simp only [↓reduceIte]
      refine ⟨?_, by simp [hCap0]⟩
      intro kv hMem
      cases hMem
    | false =>
      have hCapPos : 1 ≤ c.cap := by
        cases hCap : c.cap with
        | zero => simp [hCap] at hZero
        | succ k => omega
      simp only [Bool.false_eq_true, ↓reduceIte]
      by_cases hFull : c.entries.length ≥ c.cap
      · simp only [hFull, ↓reduceIte]
        refine ⟨?_, by simpa using hCapPos⟩
        intro kv hMem
        simp only [List.mem_singleton] at hMem
        subst hMem
        rfl
      · simp only [hFull, ↓reduceIte]
        refine ⟨?_, ?_⟩
        · intro kv hMem
          simp only [List.mem_cons] at hMem
          cases hMem with
          | inl hEq =>
            subst hEq
            rfl
          | inr hOld => exact hSound kv hOld
        · simp only [List.length_cons]
          omega

/-! ### Part 3: Fast Rust `Model.objects.create(**kwargs)` Equivalence Theorems (18-24) -/

-- Theorem 18: Presence of `pre_init` or `post_init` listeners disables fast Rust create completely.
theorem fastCreate_bypasses_when_pre_or_post_init_present
    (cfg : FastCreateConfig)
    (hSig : cfg.hasPreInit = true ∨ cfg.hasPostInit = true) :
    canUseFastCreate cfg = false := by
  unfold canUseFastCreate
  cases hSig with
  | inl hPre => simp [hPre]
  | inr hPost => simp [hPost]

-- Theorem 19: Combined direct instance + parameter extraction requires no `pre_save` listeners.
theorem fastCreate_direct_extract_requires_no_presave
    (cfg : FastCreateConfig)
    (hDir : canUseDirectExtract cfg = true) :
    cfg.hasPreSave = false ∧ canUseFastCreate cfg = true := by
  unfold canUseDirectExtract at hDir
  rw [Bool.and_eq_true] at hDir
  exact ⟨by simpa using hDir.2, hDir.1⟩

-- Theorem 20: Instance-only fast construction (`extract_params=false`) remains enabled even when
-- `pre_save` listeners exist, bypassing Python `Model.__init__` on the `pre_save` path.
theorem fastCreate_instance_only_allowed_with_presave
    (cfg : FastCreateConfig)
    (hStd : cfg.standardInit = true)
    (hNotMti : cfg.notMti = true)
    (hDesc : cfg.noCustomDesc = true)
    (hFile : cfg.noFileFields = true)
    (hNoPre : cfg.hasPreInit = false)
    (hNoPost : cfg.hasPostInit = false)
    (hPreSave : cfg.hasPreSave = true) :
    canUseFastCreate cfg = true ∧ canUseDirectExtract cfg = false := by
  unfold canUseDirectExtract canUseFastCreate
  simp [hStd, hNotMti, hDesc, hFile, hNoPre, hNoPost, hPreSave]

-- Theorem 21: When Phase 1 validation rejects an invalid/unknown/unsaved-FK kwarg,
-- `rustFastCreateAndExtract` returns `none` with zero callable-default side effects (`nextSeed = seed`).
theorem fastCreate_invalid_kwarg_zero_callable_side_effects
    (cfg : FastCreateConfig)
    (fields : List FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat)
    (hBad : phase1Validate fields kwargs = false) :
    rustFastCreateAndExtract cfg fields kwargs seed = (none, seed) := by
  unfold rustFastCreateAndExtract
  simp [hBad]

-- Theorem 22: Two sequential fast creates with an omitted callable default produce strictly
-- distinct generated values (never sharing a mutable default instance across objects).
theorem fastCreate_callable_defaults_fresh_across_calls
    (f : FcFieldSpec) (kwargs : List (String × FcKwargVal)) (seed : Nat)
    (hDef : f.defaultSpec = .callableSeq)
    (hNoAtt : lookupKwarg kwargs f.attname = none)
    (hNoFk : f.fkName = none) :
    let r1 := resolveSingleField f kwargs seed
    let r2 := resolveSingleField f kwargs r1.2.2
    r1.1 ≠ r2.1 ∧ r2.2.2 = seed + 2 := by
  dsimp only
  simp only [resolveSingleField, hNoAtt, hNoFk, hDef]
  constructor
  · intro hEq
    injection hEq with hInt
    have hNat : seed = seed + 1 := Int.ofNat.inj hInt
    omega
  · trivial

-- Theorem 23: Passing a saved FK object kwarg populates both `attname` with the target value
-- and `_state.fields_cache[fkName]` with the related object identity.
theorem fastCreate_fk_obj_populates_attname_and_fields_cache
    (f : FcFieldSpec) (fn : String) (relId : Nat) (targetVal : FcVal)
    (kwargs : List (String × FcKwargVal)) (seed : Nat)
    (hFkName : f.fkName = some fn)
    (hNoAtt : lookupKwarg kwargs f.attname = none)
    (hFkKw : lookupKwarg kwargs fn = some (.fkObj relId targetVal true)) :
    resolveSingleField f kwargs seed = (targetVal, some (fn, relId), seed) := by
  simp [resolveSingleField, hNoAtt, hFkName, hFkKw]

-- Theorem 24: On eligible models with valid kwargs, `rustFastCreateAndExtract` produces the exact
-- same instance `__dict__`, `fields_cache`, insert `db_params`, `include_pk`, and callable seed
-- as running Django's `Model.__init__` followed by parameter extraction.
theorem fastCreate_equiv_django_init_and_extract
    (cfg : FastCreateConfig)
    (fields : List FcFieldSpec)
    (kwargs : List (String × FcKwargVal))
    (seed : Nat)
    (hDir : canUseDirectExtract cfg = true)
    (hValid : phase1Validate fields kwargs = true) :
    (rustFastCreateAndExtract cfg fields kwargs seed).1 =
      some (djangoModelInitAndExtract fields kwargs seed) := by
  unfold rustFastCreateAndExtract djangoModelInitAndExtract
  simp [hDir, hValid]

#print axioms pgEmptySavepoint_elision_equiv
#print axioms pgEmptySavepoint_elision_queue_unchanged
#print axioms pgQueueSavepoint_refines_eager
#print axioms pgQueueSavepointCommit_refines_eager
#print axioms pgExecQueryPipelined_flushes_strictly_before_query
#print axioms pgExecQueryPipelined_error_leaves_pending_empty
#print axioms pgLocalSavepointRollback_preserves_sid_and_refines_eager
#print axioms pgOutOfOrderRelease_refuses_local_rollback_and_flushes
#print axioms pgOuterRollback_discards_pending_and_refines_eager
#print axioms pgDebugCursor_flushes_before_capture
#print axioms directWireWrite_falls_back_on_debug_or_logged
#print axioms directWireWrite_falls_back_on_execute_wrappers
#print axioms directWireWrite_falls_back_on_needs_rollback
#print axioms directWireWrite_preserves_rowcount_and_errors
#print axioms returningWireRows_no_double_conversion
#print axioms sqliteConvertCache_hit_equiv_fresh
#print axioms sqliteConvertCache_preserves_soundness_and_bound
#print axioms fastCreate_bypasses_when_pre_or_post_init_present
#print axioms fastCreate_direct_extract_requires_no_presave
#print axioms fastCreate_instance_only_allowed_with_presave
#print axioms fastCreate_invalid_kwarg_zero_callable_side_effects
#print axioms fastCreate_callable_defaults_fresh_across_calls
#print axioms fastCreate_fk_obj_populates_attname_and_fields_cache
#print axioms fastCreate_equiv_django_init_and_extract

end Stochelo
