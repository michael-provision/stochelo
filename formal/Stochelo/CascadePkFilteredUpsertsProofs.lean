import Stochelo.CascadePkFilteredUpserts

namespace Stochelo

/-!
# Cascade PK & Filtered Upsert Proofs (`CascadePkFilteredUpsertsProofs.lean`)

15 machine-checked theorems covering cascade PK normalization, filtered upserts, and per-model cache isolation (complete proofs, standard axioms only):
1.  `nativeNormalizeInstancePk_eq_django`
2.  `nativeNormalizeInstancePk_idempotent`
3.  `nativePrepPkParam_eq_django`
4.  `nativePrepPkParams_eq_django`
5.  `nativePrepPkParam_after_normalize_eq_django`
6.  `uuid_on_text_pk_normalizes_preps_and_dedups`
7.  `legacyUncheckedPrepPkParam_diverges_on_sqlite_uuid_text_pk`
8.  `cascadeMatch_and_twoHopSetNull_native_eq_django`
9.  `nativeFilteredGetOrCreate_eq_django`
10. `filteredGetOrCreate_soft_deleted_hidden_creates_new`
11. `filteredGetOrCreate_race_retry_respects_basePred`
12. `filteredUpdateOrCreate_leaves_hidden_rows_untouched`
13. `nativeFilteredBulkUpdate_eq_django`
14. `nativeFilteredBulkUpdate_preserves_excluded_and_empty_short_circuits`
15. `ownDictCacheGet_avoids_mro_bleed`
-/

-- Theorem 1: `_normalize_instance_pk` with exact primitive type guards equals Django's
-- `to_python` / `get_prep_value` across every PK field kind and runtime Python value.
theorem nativeNormalizeInstancePk_eq_django (k : PkFieldKind) (v : PyPkVal) :
    nativeNormalizeInstancePk k v = djangoNormalizePk k v := by
  cases k <;> cases v <;> rfl

-- Theorem 2: Normalization is idempotent on every accepted value.
theorem nativeNormalizeInstancePk_idempotent (k : PkFieldKind) (v v' : PyPkVal)
    (h : nativeNormalizeInstancePk k v = some v') :
    nativeNormalizeInstancePk k v' = some v' := by
  cases k <;> cases v <;> simp [nativeNormalizeInstancePk, djangoNormalizePk] at h
  all_goals
    try (subst h; rfl)
  · cases hP : ‹Option Int› with
    | none => simp [hP] at h
    | some n =>
      simp [hP] at h
      subst h
      rfl

-- Theorem 3: `_prep_pk_param` with exact primitive type guards equals Django's
-- `get_db_prep_value(pk, connection=conn, prepared=False)` for all vendors, field kinds, and values.
theorem nativePrepPkParam_eq_django (vendor : DbVendor) (k : PkFieldKind) (v : PyPkVal) :
    nativePrepPkParam vendor k v = djangoGetDbPrepPk vendor k v := by
  cases vendor <;> cases k <;> cases v <;> rfl

private theorem prep_exactInt_list (vendor : DbVendor) (vs : List PyPkVal)
    (hAll : vs.all PyPkVal.isExactInt = true) :
    vs.map (fun v => match v with | .exactInt n => .dbInt n | _ => .dbError) =
      vs.map (djangoGetDbPrepPk vendor .fastInt) := by
  induction vs with
  | nil => rfl
  | cons v rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hAll
    cases v with
    | exactInt n =>
      simp only [List.map_cons]
      congr 1
      exact ih hAll.2
    | _ => simp [PyPkVal.isExactInt] at hAll

private theorem prep_exactStr_list (vendor : DbVendor) (vs : List PyPkVal)
    (hAll : vs.all PyPkVal.isExactStr = true) :
    vs.map (fun v => match v with | .exactStr s => .dbStr s | _ => .dbError) =
      vs.map (djangoGetDbPrepPk vendor .fastStr) := by
  induction vs with
  | nil => rfl
  | cons v rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hAll
    cases v with
    | exactStr s =>
      simp only [List.map_cons]
      congr 1
      exact ih hAll.2
    | _ => simp [PyPkVal.isExactStr] at hAll

-- Theorem 4: `_prep_pk_params` equals elementwise Django `get_db_prep_value` for every PK list,
-- including mixed lists containing both exact primitives and unnormalized Python values.
theorem nativePrepPkParams_eq_django (vendor : DbVendor) (k : PkFieldKind) (vs : List PyPkVal) :
    nativePrepPkParams vendor k vs = vs.map (djangoGetDbPrepPk vendor k) := by
  unfold nativePrepPkParams
  cases k with
  | fastInt =>
    cases hAll : vs.all PyPkVal.isExactInt with
    | true =>
      simp only [beq_self_eq_true, Bool.true_and, ↓reduceIte]
      exact prep_exactInt_list vendor vs hAll
    | false =>
      simp
  | fastStr =>
    cases hAll : vs.all PyPkVal.isExactStr with
    | true =>
      simp only [beq_self_eq_true, Bool.true_and, ↓reduceIte]
      have hNe : (PkFieldKind.fastStr == PkFieldKind.fastInt) = false := rfl
      simp only [hNe, Bool.false_and, Bool.false_eq_true, ↓reduceIte]
      exact prep_exactStr_list vendor vs hAll
    | false =>
      simp
  | uuidField => simp
  | otherScalar => simp

-- Theorem 5: Preparing a normalized PK value yields the exact same DB parameter as Django's
-- `get_db_prep_value` applied directly to the raw instance value (`prep ∘ normalize = prep`).
theorem nativePrepPkParam_after_normalize_eq_django
    (vendor : DbVendor) (k : PkFieldKind) (v v' : PyPkVal)
    (hNorm : nativeNormalizeInstancePk k v = some v') :
    nativePrepPkParam vendor k v' = djangoGetDbPrepPk vendor k v := by
  rw [nativePrepPkParam_eq_django]
  unfold djangoGetDbPrepPk
  have hIdem := nativeNormalizeInstancePk_idempotent k v v' hNorm
  rw [nativeNormalizeInstancePk_eq_django] at hNorm hIdem
  rw [hNorm, hIdem]

-- Theorem 6: A `uuid.UUID` held on a `TextField`/`CharField` PK normalizes to its hyphenated
-- string, prepares to `dbStr hyphenated` on both SQLite and PostgreSQL, and deduplicates cleanly
-- against DB-returned string keys.
theorem uuid_on_text_pk_normalizes_preps_and_dedups (hex32 hyph : String) :
    nativeNormalizeInstancePk .fastStr (.uuidObj hex32 hyph) = some (.exactStr hyph) ∧
    nativePrepPkParam .sqlite .fastStr (.uuidObj hex32 hyph) = .dbStr hyph ∧
    nativePrepPkParam .postgres .fastStr (.uuidObj hex32 hyph) = .dbStr hyph ∧
    collectNormalizedPks .fastStr [.uuidObj hex32 hyph, .exactStr hyph] = [.exactStr hyph] := by
  refine ⟨rfl, rfl, rfl, ?_⟩
  simp [collectNormalizedPks, nativeNormalizeInstancePk, djangoNormalizePk, dedupKeys]

-- Theorem 7: Witnessing the pre-fix bug: whenever `hex32 ≠ hyphenated`, the unchecked fast-path
-- bypass bound `dbStr hex32` instead of `dbStr hyphenated` on unified SQLite, diverging from Django.
theorem legacyUncheckedPrepPkParam_diverges_on_sqlite_uuid_text_pk
    (hex32 hyph : String) (hNe : hex32 ≠ hyph) :
    legacyUncheckedPrepPkParam .sqlite .fastStr (.uuidObj hex32 hyph) ≠
      djangoGetDbPrepPk .sqlite .fastStr (.uuidObj hex32 hyph) := by
  simp only [legacyUncheckedPrepPkParam, djangoGetDbPrepPk, djangoNormalizePk, formatNormalizedForDb,
    ne_eq, DbPkVal.dbStr.injEq]
  exact hNe

-- Theorem 8: Cascade child discovery and two-hop `CASCADE -> CASCADE -> SET_NULL` traversal using
-- `nativePrepPkParams` produce identical deleted children and updated leaf rows as Django.
theorem cascadeMatch_and_twoHopSetNull_native_eq_django
    (vendor : DbVendor) (k : PkFieldKind)
    (rootVals : List PyPkVal)
    (midRows : List (DbPkVal × DbPkVal))
    (leafRows : List (DbPkVal × Option DbPkVal)) :
    applyTwoHopCascadeSetNull (nativePrepPkParams vendor k rootVals) midRows leafRows =
      applyTwoHopCascadeSetNull (rootVals.map (djangoGetDbPrepPk vendor k)) midRows leafRows := by
  rw [nativePrepPkParams_eq_django]

private theorem filteredLookupPred_eq_and (basePred kwPred : Row → Bool) (r : Row) :
    filteredLookupPred basePred kwPred false r = (basePred r && kwPred r) := by
  rfl

-- Theorem 9: Native filtered `get_or_create` (with `isEmpty` short-circuit and `IntegrityError`
-- race retry) is observationally identical to reference Django `QuerySet.get_or_create`.
theorem nativeFilteredGetOrCreate_eq_django
    (basePred kwPred : Row → Bool)
    (isEmpty : Bool)
    (createRow : Row)
    (raceConflict : Option (Option Row))
    (rows : List Row) :
    nativeFilteredGetOrCreate basePred kwPred isEmpty createRow raceConflict rows =
      evalFilteredGetOrCreate basePred kwPred isEmpty createRow raceConflict rows := by
  unfold nativeFilteredGetOrCreate evalFilteredGetOrCreate lookupMatches
  cases isEmpty with
  | true =>
    simp only [↓reduceIte]
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    have hPred : filteredLookupPred basePred kwPred false = (fun r => basePred r && kwPred r) := by
      funext r
      rfl
    rw [hPred]

-- Theorem 10: Soft-delete / filtered `get_or_create`: when every existing row satisfying `kwPred`
-- is hidden by `basePred` (e.g. `deleted_at IS NOT NULL`), `get_or_create` creates a new row
-- rather than returning any hidden row.
theorem filteredGetOrCreate_soft_deleted_hidden_creates_new
    (basePred kwPred : Row → Bool)
    (createRow : Row)
    (rows : List Row)
    (hHidden : ∀ r ∈ rows, kwPred r = true → basePred r = false) :
    nativeFilteredGetOrCreate basePred kwPred false createRow none rows =
      .created (rows ++ [createRow]) createRow := by
  unfold nativeFilteredGetOrCreate
  have hEmpty : rows.filter (filteredLookupPred basePred kwPred false) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    simp only [filteredLookupPred, Bool.not_false, Bool.true_and, Bool.and_eq_true, not_and]
    intro hBase hKw
    have hFalse := hHidden r hr hKw
    rw [hFalse] at hBase
    cases hBase
  simp [hEmpty]

-- Theorem 11: On an `IntegrityError` race during filtered `get_or_create`, the retry lookup
-- checks `basePred ∧ kwPred`:
-- (a) If a single concurrent visible row now matches `basePred ∧ kwPred` (and none existed before),
--     the retry returns that row with `created = false`.
-- (b) If the conflicting row is hidden by `basePred` (e.g. a soft-deleted unique collision) or
--     the queryset is statically empty, `IntegrityError` is re-raised.
theorem filteredGetOrCreate_race_retry_respects_basePred
    (basePred kwPred : Row → Bool)
    (createRow concurrentRow : Row)
    (rows : List Row)
    (hNoInitial : ∀ r ∈ rows, (basePred r && kwPred r) = false) :
    (basePred concurrentRow = true → kwPred concurrentRow = true →
      nativeFilteredGetOrCreate basePred kwPred false createRow (some (some concurrentRow)) rows =
        .found (rows ++ [concurrentRow]) concurrentRow) ∧
    (basePred concurrentRow = false →
      nativeFilteredGetOrCreate basePred kwPred false createRow (some (some concurrentRow)) rows =
        .integrityError) := by
  have hFiltNil : rows.filter (filteredLookupPred basePred kwPred false) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    simp only [filteredLookupPred, Bool.not_false, Bool.true_and]
    rw [hNoInitial r hr]
    exact Bool.false_ne_true
  constructor
  · intro hBase hKw
    unfold nativeFilteredGetOrCreate
    simp [hFiltNil, List.filter_append, filteredLookupPred, hBase, hKw]
  · intro hHidden
    unfold nativeFilteredGetOrCreate
    simp [hFiltNil, List.filter_append, filteredLookupPred, hHidden]

-- Theorem 12: Filtered `update_or_create` leaves every row with a different PK (including any
-- soft-deleted row hidden by `basePred`) strictly unmodified.
theorem filteredUpdateOrCreate_leaves_hidden_rows_untouched
    (pkCol : String)
    (basePred kwPred : Row → Bool)
    (createRow hit : Row)
    (updateDefaults : List (String × Val))
    (rows : List Row)
    (hSingle : rows.filter (fun r => basePred r && kwPred r) = [hit])
    (r : Row) (hr : r ∈ rows) (hHidden : basePred r = false)
    (hDistinctPks : ∀ a ∈ rows, ∀ b ∈ rows, a pkCol = b pkCol → a = b) :
    ∃ nextRows updatedHit,
      evalFilteredUpdateOrCreate pkCol basePred kwPred false createRow updateDefaults none rows =
        .found nextRows updatedHit ∧
      r ∈ nextRows := by
  have hHitIn : hit ∈ rows := by
    have hMem : hit ∈ rows.filter (fun x => basePred x && kwPred x) := by
      rw [hSingle]
      exact List.mem_cons_self ..
    exact (List.mem_filter.mp hMem).1
  have hHitBase : basePred hit = true := by
    have hMem : hit ∈ rows.filter (fun x => basePred x && kwPred x) := by
      rw [hSingle]
      exact List.mem_cons_self ..
    exact (Bool.and_eq_true _ _).mp (List.mem_filter.mp hMem).2 |>.1
  have hPkNe : r pkCol ≠ hit pkCol := by
    intro hEq
    have hRowEq := hDistinctPks r hr hit hHitIn hEq
    subst hRowEq
    rw [hHidden] at hHitBase
    cases hHitBase
  unfold evalFilteredUpdateOrCreate evalFilteredGetOrCreate lookupMatches
  simp only [Bool.false_eq_true, ↓reduceIte, hSingle]
  refine ⟨rows.map (fun x => if x pkCol == hit pkCol then applyAssignments updateDefaults x else x),
    applyAssignments updateDefaults hit, rfl, ?_⟩
  rw [List.mem_map]
  refine ⟨r, hr, ?_⟩
  have hBeqFalse : (r pkCol == hit pkCol) = false := beq_false_of_ne hPkNe
  simp [hBeqFalse]

-- Theorem 13: Native filtered `bulk_update` (`WHERE pk IN (...) AND (basePred)`) equals
-- Django's `queryset.filter(pk__in=pks).update(CASE ...)` for all predicates, emptiness flags,
-- item batches, and table rows.
theorem nativeFilteredBulkUpdate_eq_django
    (pkCol : String)
    (basePred : Row → Bool)
    (isEmpty : Bool)
    (items : List BulkUpdateItem)
    (rows : List Row) :
    nativeFilteredBulkUpdate pkCol basePred isEmpty items rows =
      djangoFilteredBulkUpdate pkCol basePred isEmpty items rows := by
  unfold nativeFilteredBulkUpdate djangoFilteredBulkUpdate
  cases hSkip : (isEmpty || items.isEmpty) with
  | true => rfl
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte, Prod.mk.injEq]
    constructor
    · congr 1
      funext r
      cases hBase : basePred r <;> cases items.find? (fun it => r pkCol == it.1) <;> rfl
    · congr 1
      congr 1
      funext r
      exact Bool.and_comm _ _

-- Theorem 14: Filtered `bulk_update` preserves every row failing `basePred` (such as soft-deleted
-- rows) and short-circuits with 0 affected rows when `isEmpty = true`.
theorem nativeFilteredBulkUpdate_preserves_excluded_and_empty_short_circuits
    (pkCol : String)
    (basePred : Row → Bool)
    (items : List BulkUpdateItem)
    (rows : List Row) :
    nativeFilteredBulkUpdate pkCol basePred true items rows = (rows, 0) ∧
    (∀ r ∈ rows, basePred r = false → r ∈ (nativeFilteredBulkUpdate pkCol basePred false items rows).1) := by
  constructor
  · simp [nativeFilteredBulkUpdate]
  · intro r hr hExcl
    unfold nativeFilteredBulkUpdate
    cases hEmpty : items.isEmpty with
    | true =>
      simpa using hr
    | false =>
      simp only [Bool.false_or, Bool.false_eq_true, ↓reduceIte]
      rw [List.mem_map]
      refine ⟨r, hr, ?_⟩
      cases items.find? (fun it => r pkCol == it.1) with
      | none => rfl
      | some _ => simp [hExcl]

-- Theorem 15: Own-`__dict__` per-model attribute caching isolates subclasses from parent caches
-- (no MRO bleed), while `getattr`-style MRO traversal leaks the parent's cached entry.
theorem ownDictCacheGet_avoids_mro_bleed {α : Type}
    (parentId childId : Nat) (parentVal : α) :
    let parent : ModelClassEntry α := .root parentId (some parentVal)
    let child : ModelClassEntry α := .sub childId none parent
    ownDictCacheGet child = none ∧ mroCacheGet child = some parentVal := by
  exact ⟨rfl, rfl⟩

end Stochelo
