import Stochelo.AutoNowCoercion

namespace Stochelo

/-- Theorem 1: For every eligible field, Stochelo's insert value resolution matches Django's
`Model.__init__` + `Field.pre_save(add=true)` identically across `auto_now`, `auto_now_add`,
Python `default`, and constant literal `db_default`. -/
theorem stochelo_insert_matches_django
    (spec : WriteFieldSpec)
    (explicitVal : Option Val)
    (nowVal : Val)
    (hElig : fieldInsertEligible spec = true) :
    stocheloResolveInsertVal spec explicitVal nowVal =
      djangoResolveInsertVal spec explicitVal nowVal := by
  unfold fieldInsertEligible at hElig
  unfold stocheloResolveInsertVal djangoResolveInsertVal djangoPreSaveVal
  cases hAuto : spec.autoMode <;> cases hExp : explicitVal <;>
    cases hPy : spec.pyDefault <;> cases hDb : spec.dbDefault <;>
    simp [hDb] at hElig ⊢

/-- Theorem 2: On insert, both `auto_now` and `auto_now_add` always stamp `nowVal` regardless of
any explicit value supplied. -/
theorem insert_auto_now_and_add_always_stamp_now
    (spec : WriteFieldSpec) (explicitVal : Option Val) (nowVal : Val)
    (hMode : spec.autoMode = .autoNow ∨ spec.autoMode = .autoNowAdd) :
    stocheloResolveInsertVal spec explicitVal nowVal = some nowVal := by
  unfold stocheloResolveInsertVal
  rcases hMode with h | h <;> simp [h]

/-- Theorem 3: On update (`add = false`), `auto_now_add` never overwrites the existing value,
even when included in `update_fields`. -/
theorem update_auto_now_add_never_overwrites
    (spec : WriteFieldSpec) (inUpd : Bool) (nowVal curVal : Val)
    (hMode : spec.autoMode = .autoNowAdd) :
    djangoPreSaveVal spec false inUpd nowVal curVal = curVal := by
  simp [djangoPreSaveVal, hMode]

/-- Theorem 4: On update (`add = false`), `auto_now` updates iff the field is in `update_fields`
(or `update_fields` is unspecified, represented by `inUpdateFields = true`). -/
theorem update_auto_now_respects_update_fields
    (spec : WriteFieldSpec) (inUpd : Bool) (nowVal curVal : Val)
    (hMode : spec.autoMode = .autoNow) :
    djangoPreSaveVal spec false inUpd nowVal curVal =
      if inUpd then nowVal else curVal := by
  simp [djangoPreSaveVal, hMode]

/-- Theorem 5: `update_or_create` always includes every `auto_now` field even when `defaults` is
empty, while never forcibly including `auto_now_add` or regular fields. -/
theorem update_or_create_auto_now_inclusion (spec : WriteFieldSpec) :
    (spec.autoMode = .autoNow → updateOrCreateIncludesField spec false = true) ∧
    (spec.autoMode ≠ .autoNow → updateOrCreateIncludesField spec false = false) := by
  constructor
  · intro h
    simp [updateOrCreateIncludesField, h]
  · intro h
    unfold updateOrCreateIncludesField
    cases hM : spec.autoMode with
    | autoNow => exact absurd hM h
    | none => rfl
    | autoNowAdd => rfl

/-- Theorem 6: Constant literal `db_default` precedence: explicit value overrides Python `default`,
which overrides constant `db_default`, which overrides `NULL`. -/
theorem const_db_default_precedence
    (spec : WriteFieldSpec) (c : Val) (nowVal : Val)
    (hAuto : spec.autoMode = .none)
    (hDb : spec.dbDefault = .constLit c) :
    (∀ v, stocheloResolveInsertVal spec (some v) nowVal = some v) ∧
    (∀ d, spec.pyDefault = some d → stocheloResolveInsertVal spec none nowVal = some d) ∧
    (spec.pyDefault = none → stocheloResolveInsertVal spec none nowVal = some c) := by
  refine ⟨?_, ?_, ?_⟩
  · intro v
    simp [stocheloResolveInsertVal, hAuto]
  · intro d hPy
    simp [stocheloResolveInsertVal, hAuto, hPy]
  · intro hPy
    simp [stocheloResolveInsertVal, hAuto, hPy, hDb]

/-- Theorem 7: Non-constant `db_default` expressions (`Now()`, etc.) and `db_default` primary keys
are unconditionally rejected for native insert (forcing fallback to Django + `RETURNING`). -/
theorem non_const_and_pk_db_default_fallback (spec : WriteFieldSpec) :
    (spec.dbDefault = .exprNonConst → fieldInsertEligible spec = false) ∧
    (spec.isPk = true → ∀ c, spec.dbDefault = .constLit c → fieldInsertEligible spec = false) := by
  constructor
  · intro h
    simp [fieldInsertEligible, h]
  · intro hPk c hDb
    simp [fieldInsertEligible, hPk, hDb]

/-- Theorem 8: `TextChoices` canonicalizes identically to its underlying `rawStr` value, and
`IntegerChoices` canonicalizes identically to its underlying `rawInt` value, while `Bool` is never
accepted as an integer or string choice. -/
theorem choices_canonicalization_sound (s : String) (n : Int) (b : Bool) :
    canonicalizeForStrField (.textChoice s) = canonicalizeForStrField (.rawStr s) ∧
    canonicalizeForIntField (.intChoice n) = canonicalizeForIntField (.rawInt n) ∧
    canonicalizeForIntField (.rawBool b) = none ∧
    canonicalizeForStrField (.rawBool b) = none := by
  simp [canonicalizeForStrField, canonicalizeForIntField]

/-- Theorem 9: Whenever `isDateTimeExtractTzSafe` holds, the effective timezone offset is 0
minutes (naive or pure UTC), so zero-offset SQLite/PostgreSQL extract SQL is exact. -/
theorem datetime_extract_tz_safe_iff_zero_offset (useTz : Bool) (settingsTz activeTz : String) :
    isDateTimeExtractTzSafe useTz settingsTz activeTz = true ↔
      effectiveTzOffsetMinutes useTz settingsTz activeTz = some 0 := by
  unfold isDateTimeExtractTzSafe effectiveTzOffsetMinutes
  cases useTz <;> simp

/-- Theorem 10: Any active non-UTC timezone override immediately disables native `USE_TZ=True`
extracts regardless of `settings.TIME_ZONE`. -/
theorem non_utc_active_tz_forces_fallback (settingsTz activeTz : String) (h : activeTz ≠ "UTC") :
    isDateTimeExtractTzSafe true settingsTz activeTz = false := by
  unfold isDateTimeExtractTzSafe
  have hbeq : (activeTz == "UTC") = false := beq_false_of_ne h
  simp [hbeq]

end Stochelo
