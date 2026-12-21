import Stochelo.CustomModelSignals

namespace Stochelo

/-- Theorem 1: When all concrete columns are loaded in concrete order (`loadedAtts = concreteAtts`),
`expandDeferredValues` maps every field to `HydratedVal.loaded` with its exact positional value. -/
theorem expand_full_load_preserves_all
    (concreteAtts : List String)
    (vals : List Val)
    (hLen : vals.length = concreteAtts.length) :
    ∀ (allAtts : List String),
      (∀ a, a ∈ concreteAtts → allAtts.contains a = true) →
      expandDeferredValues concreteAtts allAtts vals =
        (concreteAtts.zip vals).map (fun (a, v) => (a, HydratedVal.loaded v)) := by
  induction concreteAtts generalizing vals with
  | nil =>
    intro allAtts _
    cases vals with
    | nil => rfl
    | cons _ _ => simp at hLen
  | cons a rest ih =>
    intro allAtts hMem
    cases vals with
    | nil => simp at hLen
    | cons v vs =>
      have hHead : allAtts.contains a = true := hMem a (List.Mem.head rest)
      have hHeadMem : a ∈ allAtts := List.contains_iff_mem.mp hHead
      have hRest : ∀ x, x ∈ rest → allAtts.contains x = true :=
        fun x hx => hMem x (List.Mem.tail a hx)
      have hLen' : vs.length = rest.length := by
        simpa using hLen
      simp [expandDeferredValues, hHeadMem, ih vs hLen' allAtts hRest]

/-- Theorem 2: Any concrete field absent from `loadedAtts` is expanded to `HydratedVal.deferred`,
matching Django's `Model.from_db` deferred-loading semantics. -/
theorem expand_deferred_marks_omitted
    (concreteAtts loadedAtts : List String)
    (vals : List Val)
    (att : String)
    (hIn : att ∈ concreteAtts)
    (hNotLoaded : loadedAtts.contains att = false) :
    (att, HydratedVal.deferred) ∈ expandDeferredValues concreteAtts loadedAtts vals := by
  induction concreteAtts generalizing vals with
  | nil => cases hIn
  | cons x xs ih =>
    simp only [expandDeferredValues]
    cases hIn with
    | head =>
      have hNotMem : att ∉ loadedAtts := by
        intro hM
        have hTrue : loadedAtts.contains att = true := List.contains_iff_mem.mpr hM
        rw [hNotLoaded] at hTrue
        cases hTrue
      simp [hNotMem]
    | tail _ hTail =>
      cases hX : loadedAtts.contains x with
      | false =>
        exact List.Mem.tail _ (ih vals hTail)
      | true =>
        cases vals with
        | nil => exact List.Mem.tail _ (ih [] hTail)
        | cons v vs => exact List.Mem.tail _ (ih vs hTail)

/-- Theorem 3: When SQLite boolean coercion matches Django's decoded values for base fields,
related fields, and annotations, Stochelo's `from_db` hydration matches Django's `ModelIterable`
identically (including custom `__init__`, custom `from_db`, and `pre_init`/`post_init`). -/
theorem stochelo_from_db_matches_django
    {α β : Type}
    (baseConcrete baseLoaded : List String)
    (baseBoolMask : List Bool)
    (baseRawVals baseDecodedVals : List Val)
    (baseFromDb : List (String × HydratedVal) → α)
    (relPk : Val)
    (relConcrete relLoaded : List String)
    (relBoolMask : List Bool)
    (relRawVals relDecodedVals : List Val)
    (relFromDb : List (String × HydratedVal) → β)
    (annBoolMask : List Bool)
    (annRawPairs annDecodedPairs : List (String × Val))
    (hBase : applyBoolMask baseBoolMask baseRawVals = baseDecodedVals)
    (hRel : applyBoolMask relBoolMask relRawVals = relDecodedVals)
    (hAnn : (annRawPairs.zip annBoolMask).map (fun ((k, v), b) => (k, coerceSqliteBool b v)) =
      annDecodedPairs) :
    stocheloFromDbHydrate
        baseConcrete baseLoaded baseBoolMask baseRawVals baseFromDb
        relPk relConcrete relLoaded relBoolMask relRawVals relFromDb
        annBoolMask annRawPairs =
      djangoModelIterableHydrate
        baseConcrete baseLoaded baseDecodedVals baseFromDb
        relPk relConcrete relLoaded relDecodedVals relFromDb
        annDecodedPairs := by
  unfold stocheloFromDbHydrate djangoModelIterableHydrate populateSelectRelated
  cases relPk.isNull <;> simp [hBase, hRel, hAnn]

/-- Theorem 4: For nullable `select_related` joins, either a SQL NULL target PK or an absent
parent relation skips invoking target `from_db` and stores `none` in the relation cache. -/
theorem select_related_null_or_missing_parent_skips_from_db
    {α : Type}
    (parentPresent : Bool)
    (targetPk : Val)
    (concreteAtts loadedAtts : List String)
    (boolMask : List Bool)
    (rawVals : List Val)
    (fromDb : List (String × HydratedVal) → α)
    (hSkip : parentPresent = false ∨ targetPk = .null) :
    populateSelectRelated parentPresent targetPk concreteAtts loadedAtts boolMask rawVals fromDb =
      { cachedObj := none, fromDbInvoked := false } := by
  unfold populateSelectRelated
  rcases hSkip with hParent | hPk
  · simp [hParent]
  · cases parentPresent <;> simp [hPk, Val.isNull]

/-- Theorem 5: Delegating `create()` / `save()` through a subclass `save()` override preserves
custom pre-logic, executes the native SQL write on the mutated instance state, and preserves
custom post-logic whenever `super().save()` is invoked. -/
theorem custom_save_delegation_preserves_pre_write_post
    {σ : Type}
    (hook : CustomSaveHook σ)
    (djangoSuper nativeSuper : σ → σ)
    (s : σ)
    (hSuperEq : ∀ x, nativeSuper x = djangoSuper x) :
    execCustomSave hook nativeSuper s = execCustomSave hook djangoSuper s := by
  unfold execCustomSave
  cases hook.callsSuper with
  | false => rfl
  | true => simp [hSuperEq]

/-- Theorem 6: A subclass `save()` override that does not call `super().save()` performs no
underlying DB write and returns `customPost (customPre s)` cleanly. -/
theorem custom_save_without_super_skips_db_write
    {σ : Type}
    (hook : CustomSaveHook σ)
    (superSave : σ → σ)
    (s : σ)
    (hNoSuper : hook.callsSuper = false) :
    execCustomSave hook superSave s = hook.customPost (hook.customPre s) := by
  simp [execCustomSave, hNoSuper]

/-- Theorem 7: `_base_manager` guard soundness:
- Pure inserts remain eligible even when `get_queryset()` is overridden, provided `_insert` is standard.
- Updates require standard `get_queryset()`, standard `_insert`, and standard `_update`. -/
theorem base_manager_insert_vs_update_guard (mgr : BaseManagerSpec) :
    (mgr.customInsert = false → baseManagerAllowsNative mgr .insertOnly = true) ∧
    (mgr.customGetQueryset = true → baseManagerAllowsNative mgr .updateCapable = false) ∧
    (mgr.customInsert = true → baseManagerAllowsNative mgr .insertOnly = false) ∧
    (mgr.customGetQueryset = false → mgr.customInsert = false → mgr.customUpdate = false →
      baseManagerAllowsNative mgr .updateCapable = true) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro h; simp [baseManagerAllowsNative, h]
  · intro h; simp [baseManagerAllowsNative, h]
  · intro h; simp [baseManagerAllowsNative, h]
  · intro h1 h2 h3; simp [baseManagerAllowsNative, h1, h2, h3]

/-- Theorem 8: Stochelo's native save lifecycle (including `_fallback_after_pre_save`) matches
Django's `Model.save` -> `save_base` -> `_save_table` identically across all signal, `auto_now`,
`update_fields`, proxy, and failure combinations. -/
theorem stochelo_save_lifecycle_matches_django
    (cfg : SaveLifecycleConfig)
    (initVal : Val) :
    execStocheloSaveLifecycle cfg initVal = execDjangoSaveLifecycle cfg initVal := by
  unfold execStocheloSaveLifecycle execDjangoSaveLifecycle
  cases cfg.updateFields with
  | none =>
    cases cfg.preSaveFails <;>
      cases cfg.nativeWriteEligible <;>
      cases cfg.dbWriteFails <;>
      simp
  | some xs =>
    cases xs with
    | nil => rfl
    | cons _ _ =>
      cases cfg.preSaveFails <;>
        cases cfg.nativeWriteEligible <;>
        cases cfg.dbWriteFails <;>
        simp

/-- Theorem 9: Receiver mutations made inside `pre_save` are visible to the DB write and `post_save`
for standard fields (`autoMode = .none`). -/
theorem pre_save_mutation_visible_to_db_write
    (cfg : SaveLifecycleConfig)
    (initVal : Val)
    (hNonEmpty : cfg.updateFields ≠ some [])
    (hNoPreFail : cfg.preSaveFails = false)
    (hNoDbFail : cfg.dbWriteFails = false)
    (hAutoNone : cfg.autoMode = .none) :
    (execStocheloSaveLifecycle cfg initVal).finalVal = cfg.preSaveMutate initVal ∧
    SaveEvent.dbWrite cfg.isInsert (cfg.preSaveMutate initVal) ∈
      (execStocheloSaveLifecycle cfg initVal).events := by
  rw [stochelo_save_lifecycle_matches_django]
  unfold execDjangoSaveLifecycle applyFieldPreSaveStep
  cases hUpd : cfg.updateFields with
  | none =>
    simp [hNoPreFail, hNoDbFail, hAutoNone]
  | some xs =>
    cases xs with
    | nil => exact absurd hUpd hNonEmpty
    | cons _ _ =>
      simp [hNoPreFail, hNoDbFail, hAutoNone]

/-- Theorem 10: `auto_now` (and `auto_now_add` on insert) executes AFTER `pre_save` and BEFORE
the DB write, overwriting `pre_save` mutations with `nowVal` for both the DB write and `post_save`. -/
theorem auto_now_runs_after_pre_save_before_db_write
    (cfg : SaveLifecycleConfig)
    (initVal : Val)
    (hNonEmpty : cfg.updateFields ≠ some [])
    (hNoPreFail : cfg.preSaveFails = false)
    (hNoDbFail : cfg.dbWriteFails = false)
    (hAutoStamp :
      (cfg.autoMode = .autoNow ∧ (cfg.isInsert = true ∨ cfg.inUpdateFields = true)) ∨
      (cfg.autoMode = .autoNowAdd ∧ cfg.isInsert = true)) :
    (execStocheloSaveLifecycle cfg initVal).finalVal = cfg.nowVal ∧
    SaveEvent.dbWrite cfg.isInsert cfg.nowVal ∈
      (execStocheloSaveLifecycle cfg initVal).events := by
  rw [stochelo_save_lifecycle_matches_django]
  have hStamp : applyFieldPreSaveStep cfg (cfg.preSaveMutate initVal) = cfg.nowVal := by
    unfold applyFieldPreSaveStep
    rcases hAutoStamp with ⟨hM, hCond⟩ | ⟨hM, hIns⟩
    · rcases hCond with hI | hU
      · simp [hM, hI]
      · simp [hM, hU]
    · simp [hM, hIns]
  unfold execDjangoSaveLifecycle
  cases hUpd : cfg.updateFields with
  | none =>
    simp [hNoPreFail, hNoDbFail, hStamp]
  | some xs =>
    cases xs with
    | nil => exact absurd hUpd hNonEmpty
    | cons _ _ =>
      simp [hNoPreFail, hNoDbFail, hStamp]

/-- Theorem 11: Passing an empty `update_fields` collection short-circuits immediately with
zero signals (`pre_save` / `post_save`) and zero DB writes. -/
theorem empty_update_fields_suppresses_all_signals_and_writes
    (cfg : SaveLifecycleConfig)
    (initVal : Val)
    (hEmpty : cfg.updateFields = some []) :
    (execStocheloSaveLifecycle cfg initVal).events = [] ∧
    (execStocheloSaveLifecycle cfg initVal).succeeded = true := by
  simp [execStocheloSaveLifecycle, hEmpty]

/-- Theorem 12: An exception in `pre_save` aborts before any DB write and suppresses `post_save`. -/
theorem pre_save_failure_aborts_write_and_post_save
    (cfg : SaveLifecycleConfig)
    (initVal : Val)
    (hPreFail : cfg.preSaveFails = true) :
    ((execStocheloSaveLifecycle cfg initVal).events.filter isDbWriteEvent) = [] ∧
    ((execStocheloSaveLifecycle cfg initVal).events.filter isPostSaveEvent) = [] := by
  rw [stochelo_save_lifecycle_matches_django]
  unfold execDjangoSaveLifecycle
  cases cfg.updateFields with
  | none =>
    cases cfg.concreteAutoCreated <;> simp [hPreFail, isDbWriteEvent, isPostSaveEvent]
  | some xs =>
    cases xs with
    | nil => simp
    | cons _ _ =>
      cases cfg.concreteAutoCreated <;> simp [hPreFail, isDbWriteEvent, isPostSaveEvent]

/-- Theorem 13: Even when native write eligibility fails after `pre_save` (`_fallback_after_pre_save`),
`pre_save` is dispatched at most once and `post_save` is dispatched at most once. -/
theorem fallback_after_pre_save_dispatches_each_signal_at_most_once
    (cfg : SaveLifecycleConfig)
    (initVal : Val) :
    ((execStocheloSaveLifecycle cfg initVal).events.filter isPreSaveEvent).length ≤ 1 ∧
    ((execStocheloSaveLifecycle cfg initVal).events.filter isPostSaveEvent).length ≤ 1 := by
  rw [stochelo_save_lifecycle_matches_django]
  unfold execDjangoSaveLifecycle
  cases cfg.updateFields with
  | none =>
    cases cfg.concreteAutoCreated <;>
      cases cfg.preSaveFails <;>
      cases cfg.dbWriteFails <;>
      simp [List.filter, isPreSaveEvent, isPostSaveEvent]
  | some xs =>
    cases xs with
    | nil => simp
    | cons _ _ =>
      cases cfg.concreteAutoCreated <;>
        cases cfg.preSaveFails <;>
        cases cfg.dbWriteFails <;>
        simp [List.filter, isPreSaveEvent, isPostSaveEvent]

/-- Theorem 14: Auto-created concrete models suppress both `pre_save` and `post_save`; non-auto-created
models (including proxy models) dispatch both signals with `sender = originModel` and exact `created`. -/
theorem auto_created_and_proxy_origin_signal_invariants
    (cfg : SaveLifecycleConfig)
    (initVal : Val)
    (hNonEmpty : cfg.updateFields ≠ some [])
    (hNoPreFail : cfg.preSaveFails = false)
    (hNoDbFail : cfg.dbWriteFails = false) :
    (cfg.concreteAutoCreated = true →
      ((execStocheloSaveLifecycle cfg initVal).events.filter isPreSaveEvent) = [] ∧
      ((execStocheloSaveLifecycle cfg initVal).events.filter isPostSaveEvent) = []) ∧
    (cfg.concreteAutoCreated = false →
      SaveEvent.preSave cfg.originModel cfg.updateFields ∈
        (execStocheloSaveLifecycle cfg initVal).events ∧
      SaveEvent.postSave cfg.originModel cfg.isInsert cfg.updateFields
          (execStocheloSaveLifecycle cfg initVal).finalVal ∈
        (execStocheloSaveLifecycle cfg initVal).events) := by
  rw [stochelo_save_lifecycle_matches_django]
  constructor
  · intro hAuto
    unfold execDjangoSaveLifecycle
    cases hUpd : cfg.updateFields with
    | none => simp [hAuto, hNoPreFail, hNoDbFail, isPreSaveEvent, isPostSaveEvent]
    | some xs =>
      cases xs with
      | nil => exact absurd hUpd hNonEmpty
      | cons _ _ => simp [hAuto, hNoPreFail, hNoDbFail, isPreSaveEvent, isPostSaveEvent]
  · intro hNotAuto
    unfold execDjangoSaveLifecycle
    cases hUpd : cfg.updateFields with
    | none => simp [hNotAuto, hNoPreFail, hNoDbFail]
    | some xs =>
      cases xs with
      | nil => exact absurd hUpd hNonEmpty
      | cons _ _ => simp [hNotAuto, hNoPreFail, hNoDbFail]

end Stochelo
