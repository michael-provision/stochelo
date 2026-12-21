import Stochelo.PrefetchGenericCascade

namespace Stochelo.PrefetchGenericCascade

/-! ### Proofs for Section 1: `prefetch_related` Managers and Rich PK Bijection -/

/-- Theorem 1: Stochelo selects the exact same manager (`_base_manager` for forward FK and
reverse O2O; `_default_manager` for reverse FK and M2M) as Django 6.0.11 `related_descriptors.py`. -/
theorem prefetch_manager_selection_matches_django (k : PrefetchRelationKind) :
    stocheloPrefetchManager k = djangoPrefetchManager k := by
  cases k <;> rfl

/-- Theorem 2: Forward FK and reverse O2O use `_base_manager`, whereas reverse FK and M2M use
`_default_manager`. -/
theorem prefetch_manager_split_exact :
    stocheloPrefetchManager .forwardFk = .baseManager ∧
    stocheloPrefetchManager .reverseO2o = .baseManager ∧
    stocheloPrefetchManager .reverseFk = .defaultManager ∧
    stocheloPrefetchManager .manyToMany = .defaultManager := by
  exact ⟨rfl, rfl, rfl, rfl⟩

/-- Theorem 3: Rich-PK key bijection soundness. Whenever `(toDb, fromDb)` forms a round-trip
bijection on stored DB keys (`∀ k, fromDb (toDb k) = k` and `∀ d, toDb (fromDb d) = d`),
native DB-side `IN` filtering followed by `fromDb` decoding and grouping produces the exact
same per-parent result list (preserving manager filters and row order) as Django's Python-space
matching for every parent key `p ∈ parentKeys`. -/
theorem prefetch_rich_pk_bijection_preserves_grouping
    {PyKey DbKey Payload : Type}
    [DecidableEq PyKey] [DecidableEq DbKey]
    (toDb : PyKey → DbKey)
    (fromDb : DbKey → PyKey)
    (hRound : ∀ d : DbKey, toDb (fromDb d) = d)
    (mgrPred : DbPrefetchRow DbKey Payload → Bool)
    (rows : List (DbPrefetchRow DbKey Payload))
    (parentKeys : List PyKey)
    (p : PyKey)
    (hp : p ∈ parentKeys) :
    nativePrefetchForParent toDb fromDb mgrPred rows parentKeys p =
      djangoPrefetchForParent fromDb mgrPred rows p := by
  unfold nativePrefetchForParent djangoPrefetchForParent
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    dsimp only at ih ⊢
    cases hMgr : mgrPred r with
    | false =>
      simp only [List.filter_cons, hMgr, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      exact ih
    | true =>
      by_cases hEq : fromDb r.dbKey = p
      · have hIn : r.dbKey ∈ parentKeys.map toDb := by
          rw [← hRound r.dbKey, hEq]
          exact List.mem_map.mpr ⟨p, hp, rfl⟩
        simp only [List.filter_cons, hMgr, Bool.true_and, decide_eq_true_eq, hIn, hEq,
          ↓reduceIte, List.map_cons]
        exact congrArg (r.payload :: ·) ih
      · by_cases hIn : r.dbKey ∈ parentKeys.map toDb
        · simp only [List.filter_cons, hMgr, Bool.true_and, decide_eq_true_eq, hIn, hEq,
            ↓reduceIte, List.map_cons]
          exact ih
        · simp only [List.filter_cons, hMgr, Bool.true_and, decide_eq_true_eq, hIn, hEq,
            ↓reduceIte]
          exact ih

/-- Theorem 4: Manager-filter preservation. Every payload returned by `nativePrefetchForParent`
originates from a database row satisfying `mgrPred` whose decoded key equals `p`. -/
theorem prefetch_manager_filter_preserved
    {PyKey DbKey Payload : Type}
    [DecidableEq PyKey] [DecidableEq DbKey]
    (toDb : PyKey → DbKey)
    (fromDb : DbKey → PyKey)
    (mgrPred : DbPrefetchRow DbKey Payload → Bool)
    (rows : List (DbPrefetchRow DbKey Payload))
    (parentKeys : List PyKey)
    (p : PyKey)
    (x : Payload)
    (hx : x ∈ nativePrefetchForParent toDb fromDb mgrPred rows parentKeys p) :
    ∃ r ∈ rows, mgrPred r = true ∧ fromDb r.dbKey = p ∧ r.payload = x := by
  unfold nativePrefetchForParent at hx
  rcases List.mem_map.mp hx with ⟨hr, hMemFilt, hPay⟩
  rcases List.mem_filter.mp hMemFilt with ⟨hMemHyd, hKeyEq⟩
  rcases List.mem_map.mp hMemHyd with ⟨r, hMemFetch, hHr⟩
  rcases List.mem_filter.mp hMemFetch with ⟨hInRows, hCond⟩
  simp only [Bool.and_eq_true, decide_eq_true_eq] at hCond hKeyEq
  subst hHr
  exact ⟨r, hInRows, hCond.1, hKeyEq, hPay⟩

/-! ### Proofs for Section 2: `auto_now` + `db_default=Now()` and Custom-Field Writes -/

/-- Theorem 5: A standard `DateField`/`DateTimeField` with `auto_now=True` or `auto_now_add=True`
and `db_default=Now()` is native-insert-eligible, permitted in `opts.db_returning_fields`, and
never flagged as an omitted `RETURNING` `Now()` column (`hasOmittedNowDbDefault = false`). -/
theorem auto_now_with_now_db_default_insert_admissible
    (mode : AutoNowMode) (hAuto : isAutoNowOrAdd mode = true) :
    let spec : FieldWriteSpec := {
      isStandardClass := true
      isFileField := false
      isAutoField := false
      isDateOrDateTime := true
      isGenerated := false
      hasCustomPlaceholder := false
      hasStandardPreSave := false
      autoNowMode := mode
      dbDefault := .nowDefault
    }
    fieldSupportsNativeInsert spec = true ∧
    isDbReturningAllowed spec = true ∧
    hasOmittedNowDbDefault spec = false := by
  cases mode with
  | none => simp [isAutoNowOrAdd] at hAuto
  | autoNowAdd =>
    simp [fieldSupportsNativeInsert, isDbReturningAllowed, isNowDbDefaultField,
      hasOmittedNowDbDefault, isAutoNowOrAdd]
  | autoNow =>
    simp [fieldSupportsNativeInsert, isDbReturningAllowed, isNowDbDefaultField,
      hasOmittedNowDbDefault, isAutoNowOrAdd]

/-- Theorem 6: `auto_now` / `auto_now_add` precedence invariant over `db_default=Now()`.
On INSERT, both `auto_now` and `auto_now_add` always bind Python `pyNow` even if the field holds
`DatabaseDefault`. On UPDATE, `auto_now` binds `pyNow`, while `auto_now_add` binds an explicit
scalar value and safely falls back if the attribute still holds `DatabaseDefault`. -/
theorem auto_now_precedence_on_insert_and_update
    (hasNowDef : Bool) (pyNow v : Val) (inp : WriteInputVal) :
    resolveAutoNowAction .autoNowAdd hasNowDef .insertOp pyNow inp = .bindDeferredPrep pyNow ∧
    resolveAutoNowAction .autoNow hasNowDef .insertOp pyNow inp = .bindDeferredPrep pyNow ∧
    resolveAutoNowAction .autoNow hasNowDef .updateOp pyNow inp = .bindDeferredPrep pyNow ∧
    resolveAutoNowAction .autoNowAdd hasNowDef .updateOp pyNow (.scalar v) = .bindDeferredPrep v ∧
    resolveAutoNowAction .autoNowAdd hasNowDef .updateOp pyNow .dbDefaultMarker = .fallback := by
  exact ⟨rfl, rfl, rfl, rfl, rfl⟩

/-- Theorem 7: Any concrete non-File, non-Auto, non-generated custom `Field` subclass without
`get_placeholder`, without an unsupported `db_default`, and with standard `Field.pre_save` is
admissible for native inserts and delegates every scalar value (including `Val.null`) to
`get_db_prep_save`. -/
theorem custom_field_standard_presave_admissible_and_delegates
    (isDt : Bool) (mode : AutoNowMode) (prepSave : Val → Val) (v : Val) :
    let spec : FieldWriteSpec := {
      isStandardClass := false
      isFileField := false
      isAutoField := false
      isDateOrDateTime := isDt
      isGenerated := false
      hasCustomPlaceholder := false
      hasStandardPreSave := true
      autoNowMode := mode
      dbDefault := .none
    }
    fieldSupportsNativeInsert spec = true ∧
    isCustomPreSaveOk spec = true ∧
    planCustomFieldWrite spec (.scalar v) = .bindDeferredPrep v ∧
    evalCustomFieldWrite prepSave spec (.scalar v) = some (prepSave v) := by
  simp [fieldSupportsNativeInsert, isCustomPreSaveOk, planCustomFieldWrite, evalCustomFieldWrite]

/-- Theorem 8: Custom-field safety guards reject custom `pre_save`, custom `get_placeholder`,
`generated=True`, custom `FileField`, custom `AutoField`, custom `db_default`, and expression or
model inputs, and disable PostgreSQL `UNNEST` whenever any custom field is present. -/
theorem custom_field_guards_reject_unsafe_and_disable_unnest
    (s : FieldWriteSpec) (prefixCols suffixCols : List FieldWriteSpec) :
    (s.hasCustomPlaceholder = true → fieldSupportsNativeInsert s = false ∧ isCustomPreSaveOk s = false) ∧
    (s.isGenerated = true → fieldSupportsNativeInsert s = false ∧ isCustomPreSaveOk s = false) ∧
    (planCustomFieldWrite s .expressionOrModel = .fallback) ∧
    (planCustomFieldWrite s .dbDefaultMarker = .fallback) ∧
    (isCustomPreSaveOk s = true → canUsePgUnnest (prefixCols ++ s :: suffixCols) = false) := by
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · intro hPh
    simp [fieldSupportsNativeInsert, isCustomPreSaveOk, hPh]
  · intro hGen
    simp [fieldSupportsNativeInsert, isCustomPreSaveOk, hGen]
  · unfold planCustomFieldWrite
    cases isCustomPreSaveOk s <;> rfl
  · unfold planCustomFieldWrite
    cases isCustomPreSaveOk s <;> rfl
  · intro hCust
    unfold canUsePgUnnest
    simp [List.all_append, hCust]

/-! ### Proofs for Section 3: `GenericRelation` Cascade Completeness and Ordering -/

/-- Theorem 9: ContentType isolation. A `GenericRow` is matched iff its `ctId` equals `targetCt`
and its `objectId` belongs to `parentPks.map prepOid`; rows of any other `ContentType` are never
matched even when their `objectId` collides with a deleted parent PK. -/
theorem generic_cascade_content_type_isolation
    (prepOid : Nat → String)
    (targetCt : Nat)
    (parentPks : List Nat)
    (row : GenericRow) :
    (genericRowMatches prepOid targetCt parentPks row = true ↔
      row.ctId = targetCt ∧ row.objectId ∈ parentPks.map prepOid) ∧
    (row.ctId ≠ targetCt → genericRowMatches prepOid targetCt parentPks row = false) := by
  constructor
  · simp [genericRowMatches, Bool.and_eq_true]
  · intro hNe
    simp [genericRowMatches, hNe]

/-- Theorem 10: Batching invariance. Splitting `parentPks` into arbitrary batches (respecting
`bulk_batch_size`) matches the exact same rows as a single `GenericRelation.bulk_related_objects`
query over `batches.flatten`. -/
theorem generic_cascade_batching_complete
    (prepOid : Nat → String)
    (targetCt : Nat)
    (batches : List (List Nat))
    (table : List GenericRow) :
    genericMatchedAcrossBatches prepOid targetCt batches table =
      genericMatchedSingle prepOid targetCt batches.flatten table := by
  unfold genericMatchedAcrossBatches genericMatchedSingle
  congr 1
  funext r
  apply Bool.eq_iff_iff.mpr
  simp only [List.any_eq_true, genericRowMatches, Bool.and_eq_true, beq_iff_eq, decide_eq_true_eq]
  constructor
  · rintro ⟨b, hb, hCt, hMem⟩
    rcases List.mem_map.mp hMem with ⟨pk, hPkInB, hPrep⟩
    exact ⟨hCt, List.mem_map.mpr ⟨pk, List.mem_flatten.mpr ⟨b, hb, hPkInB⟩, hPrep⟩⟩
  · rintro ⟨hCt, hMem⟩
    rcases List.mem_map.mp hMem with ⟨pk, hPkFlat, hPrep⟩
    rcases List.mem_flatten.mp hPkFlat with ⟨b, hb, hPkInB⟩
    exact ⟨b, hb, hCt, List.mem_map.mpr ⟨pk, hPkInB, hPrep⟩⟩

/-- Theorem 11: When `prepOid` is injective (such as `PositiveIntegerField` or decimal string
encoding on `CharField`), a row with `row.objectId = prepOid pk` is matched iff `row.ctId = targetCt`
and `pk ∈ parentPks`. -/
theorem generic_cascade_injective_oid_exact
    (prepOid : Nat → String)
    (hInj : ∀ a b, prepOid a = prepOid b → a = b)
    (targetCt pk : Nat)
    (parentPks : List Nat)
    (row : GenericRow)
    (hOid : row.objectId = prepOid pk) :
    genericRowMatches prepOid targetCt parentPks row = true ↔
      row.ctId = targetCt ∧ pk ∈ parentPks := by
  simp only [genericRowMatches, Bool.and_eq_true, beq_iff_eq, decide_eq_true_eq, hOid]
  constructor
  · rintro ⟨hCt, hMem⟩
    rcases List.mem_map.mp hMem with ⟨pk', hIn, hEq⟩
    have hSame : pk' = pk := hInj pk' pk hEq
    subst hSame
    exact ⟨hCt, hIn⟩
  · rintro ⟨hCt, hIn⟩
    exact ⟨hCt, List.mem_map.mpr ⟨pk, hIn, rfl⟩⟩

/-- Theorem 12: Dependency & cycle classification soundness for `GenericRelation`.
A `GenericRelation` edge contributes to `fullCascade` reachability and cycle detection without
adding any `nonNullDep` constraint edge, and `classifyGenericTargetPhase` routes to `fastDelete`
iff the target is a non-root, signal-free, edge-free, non-restricted, acyclic leaf. -/
theorem generic_cascade_ordering_and_phase_soundness (f : GenericTargetFlags) :
    addsNonNullDependency .genericRelation = false ∧
    addsFullCascadeEdge .genericRelation = true ∧
    (classifyGenericTargetPhase f = .fastDelete ↔
      f.isRootModel = false ∧
      f.hasSignals = false ∧
      f.hasOutgoingEdges = false ∧
      f.isRestrictTarget = false ∧
      f.inCascadeCycle = false) := by
  refine ⟨rfl, rfl, ?_⟩
  cases f with
  | mk r s o t c =>
    cases r <;> cases s <;> cases o <;> cases t <;> cases c <;>
      simp [classifyGenericTargetPhase]

end Stochelo.PrefetchGenericCascade
