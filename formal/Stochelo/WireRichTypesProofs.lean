import Stochelo.WireRichTypes

namespace Stochelo

/-- Theorem 1: Custom field converters and JSONFields with custom decoders are always
rejected by wire coercion selection, forcing safe DB-API fallback. -/
theorem selectFieldWireCoercion_custom_rejected (d : WireDialect) (tz : WireTzState) :
    selectFieldWireCoercion d tz .customConverter = none ∧
    selectFieldWireCoercion d tz (.json true) = none := by
  exact ⟨rfl, rfl⟩

/-- Theorem 2: Standard rich non-datetime fields (UUID, Date, Time, Binary, standard JSON,
and bounded Decimal) always yield an admissible wire coercion tag on both SQLite and PostgreSQL. -/
theorem selectFieldWireCoercion_standard_rich_admissible
    (d : WireDialect) (tz : WireTzState) (maxDigits dp : Nat)
    (hDp : dp <= maxWireSqliteDecimalPlaces)
    (hMdPos : maxDigits > 0)
    (hMdMax : maxDigits <= maxWireSqliteDecimalDigits) :
    (selectFieldWireCoercion d tz .uuid).isSome = true ∧
    (selectFieldWireCoercion d tz .date).isSome = true ∧
    (selectFieldWireCoercion d tz .time).isSome = true ∧
    (selectFieldWireCoercion d tz .binary).isSome = true ∧
    (selectFieldWireCoercion d tz (.json false)).isSome = true ∧
    (selectFieldWireCoercion d tz (.decimal maxDigits dp)).isSome = true := by
  cases d <;> simp [selectFieldWireCoercion, hDp, hMdPos, hMdMax]

/-- Theorem 3: When `USE_TZ = false`, SQLite always maps `DateTimeField` to `.datetimeNaive`,
while PostgreSQL maps `DateTimeField` to `.datetimeNaive` iff `connTzIsUtc = true` (rejecting
non-UTC PostgreSQL sessions where `TIMESTAMPTZ` requires local timezone conversion). -/
theorem datetime_coercion_naive_when_use_tz_false
    (connUtc : Bool) (activeTz : String) :
    selectFieldWireCoercion .sqlite
      { useTz := false, connTzIsUtc := connUtc, activeTzName := activeTz }
      .datetime = some .datetimeNaive ∧
    (selectFieldWireCoercion .postgres
      { useTz := false, connTzIsUtc := connUtc, activeTzName := activeTz }
      .datetime = some .datetimeNaive ↔ connUtc = true) := by
  constructor
  · rfl
  · cases connUtc <;> simp [selectFieldWireCoercion, wireDateTimeCoercion]

/-- Theorem 4: Bidirectional UTC guard soundness under `USE_TZ = true`.
`DateTimeField` selects `.datetimeUtc` if and only if both the DB connection timezone
and the active Django timezone are UTC. -/
theorem datetime_coercion_utc_iff (d : WireDialect) (tz : WireTzState) (hUseTz : tz.useTz = true) :
    selectFieldWireCoercion d tz .datetime = some .datetimeUtc ↔
      tz.connTzIsUtc = true ∧ tz.activeTzName = "UTC" := by
  unfold selectFieldWireCoercion wireDateTimeCoercion
  cases tz with
  | mk useTz connUtc activeTz =>
    simp only at hUseTz
    subst hUseTz
    cases connUtc <;> simp

/-- Theorem 5: Under `USE_TZ = true`, any non-UTC connection timezone or non-UTC active
timezone override forces a clean fallback (`none`). -/
theorem datetime_coercion_non_utc_fallback
    (d : WireDialect) (tz : WireTzState)
    (hUseTz : tz.useTz = true)
    (hNonUtc : tz.connTzIsUtc = false ∨ tz.activeTzName ≠ "UTC") :
    selectFieldWireCoercion d tz .datetime = none := by
  unfold selectFieldWireCoercion wireDateTimeCoercion
  cases tz with
  | mk useTz connUtc activeTz =>
    simp only at hUseTz hNonUtc
    subst hUseTz
    rcases hNonUtc with hConn | hAct
    · subst hConn; simp
    · have hbeq : (activeTz == "UTC") = false := beq_false_of_ne hAct
      cases connUtc <;> simp [hbeq]

/-- Theorem 6: Model wire cache key soundness. Equal cache keys always imply identical
`DateTimeField` wire coercion tags, so `override_settings(USE_TZ=...)`, `TIME_ZONE`,
or `timezone.override(...)` can never serve a stale coercion tag from cache. -/
theorem wireCacheKey_determines_datetime_coercion
    (d : WireDialect) (tz1 tz2 : WireTzState)
    (hKey : wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2) :
    selectFieldWireCoercion d tz1 .datetime = selectFieldWireCoercion d tz2 .datetime := by
  cases tz1 with
  | mk u1 c1 a1 =>
    cases tz2 with
    | mk u2 c2 a2 =>
      cases d with
      | sqlite =>
        cases u1 <;> cases u2 <;> simp [wireCacheKeyOf] at hKey
        · rfl
        · rcases hKey with ⟨rfl, rfl⟩
          rfl
      | postgres =>
        cases u1 <;> cases u2 <;> simp [wireCacheKeyOf] at hKey
        · subst hKey
          rfl
        · rcases hKey with ⟨rfl, rfl⟩
          rfl

/-- Theorem 7: SQL NULL preservation across every non-count wire coercion tag. -/
theorem decodeRichWireCell_preserves_null (tag : WireCoercionTag) (hNotCount : tag ≠ .count) :
    decodeRichWireCell tag .null = some .null := by
  cases tag <;> simp [decodeRichWireCell] at hNotCount ⊢

/-- Theorem 8: PostgreSQL naive `TIMESTAMP` under `.datetimeUtc` is rejected, and
non-UTC PostgreSQL `USE_TZ = false` sessions force fallback before wire decoding. -/
theorem pg_timestamp_tz_mismatch_rejected (us : Int) (activeTz : String) :
    decodeRichWireCell .datetimeUtc (.pgTimestampNaive us) = none ∧
    selectFieldWireCoercion .postgres
      { useTz := false, connTzIsUtc := false, activeTzName := activeTz }
      .datetime = none := by
  exact ⟨rfl, rfl⟩

/-- Theorem 9: SQLite ISO datetime offset guard. Non-zero offsets under `.datetimeUtc`
and any explicit offset under `.datetimeNaive` fall back cleanly (`none`). -/
theorem sqlite_iso_datetime_offset_guard (us : Int) (off : Int) (hNz : off ≠ 0) :
    decodeRichWireCell .datetimeNaive (.sqliteIsoDateTime us (some off)) = none ∧
    decodeRichWireCell .datetimeUtc (.sqliteIsoDateTime us (some off)) = none := by
  constructor
  · rfl
  · simp [decodeRichWireCell, hNz]

/-- Theorem 10: Deferred-field projection on wire columns preserves exact `projectColumns`
attnames and always retains the primary key column. -/
theorem projectWireCols_attnames_eq_projectColumns
    (allCols : List WireProjectedCol) (pkAtt : String) (mode : DeferMode) :
    (projectWireCols allCols pkAtt mode).map (fun c => c.attname) =
      projectColumns (allCols.map (fun c => c.attname)) pkAtt mode := by
  cases mode with
  | deferSet ds =>
    induction allCols with
    | nil => rfl
    | cons c rest ih =>
      simp only [projectWireCols, projectColumns, List.map_cons, List.filter_cons]
      cases h : (c.attname == pkAtt || !ds.contains c.attname)
      · simpa [projectWireCols, projectColumns] using ih
      · simp only [↓reduceIte, List.map_cons]
        exact congrArg (c.attname :: ·) ih
  | onlySet os =>
    induction allCols with
    | nil => rfl
    | cons c rest ih =>
      simp only [projectWireCols, projectColumns, List.map_cons, List.filter_cons]
      cases h : (c.attname == pkAtt || os.contains c.attname)
      · simpa [projectWireCols, projectColumns] using ih
      · simp only [↓reduceIte, List.map_cons]
        exact congrArg (c.attname :: ·) ih

theorem projectWireCols_retains_pk
    (allCols : List WireProjectedCol) (pkAtt : String) (mode : DeferMode)
    (hPk : pkAtt ∈ allCols.map (fun c => c.attname)) :
    pkAtt ∈ (projectWireCols allCols pkAtt mode).map (fun c => c.attname) := by
  rw [projectWireCols_attnames_eq_projectColumns]
  cases mode with
  | deferSet ds => simp [projectColumns, List.mem_filter, hPk]
  | onlySet os => simp [projectColumns, List.mem_filter, hPk]

private theorem hydrateWireProjectedRow_attnames :
    ∀ (cols : List WireProjectedCol) (cells : List RawWireCell)
      (loaded : List (String × RichWireVal)),
      hydrateWireProjectedRow cols cells = some loaded →
      loaded.map Prod.fst = cols.map (fun c => c.attname)
  | [], [], loaded, h => by
    simp [hydrateWireProjectedRow] at h
    subst h
    rfl
  | [], _ :: _, _, h => by simp [hydrateWireProjectedRow] at h
  | _ :: _, [], _, h => by simp [hydrateWireProjectedRow] at h
  | c :: cRest, cell :: rRest, loaded, h => by
    simp only [hydrateWireProjectedRow] at h
    cases hCell : decodeRichWireCell c.tag cell with
    | none => simp [hCell] at h
    | some v =>
      simp only [hCell, bind, Option.bind] at h
      cases hTail : hydrateWireProjectedRow cRest rRest with
      | none => simp [hTail] at h
      | some tail =>
        simp only [hTail, pure, Option.some.injEq] at h
        subst h
        simp only [List.map_cons]
        congr 1
        exact hydrateWireProjectedRow_attnames cRest rRest tail hTail

/-- Theorem 11: Direct wire deferred-field hydration produces the exact same deferred
field set as Django's `Model.get_deferred_fields()` and never marks the PK deferred. -/
theorem wireHydrateDeferred_preserves_deferred_set
    (allCols : List WireProjectedCol) (pkAtt : String) (mode : DeferMode)
    (cells : List RawWireCell) (loaded : List (String × RichWireVal))
    (hHyd : hydrateWireProjectedRow (projectWireCols allCols pkAtt mode) cells = some loaded) :
    getDeferredAttnames (allCols.map (fun c => c.attname)) loaded =
      (allCols.map (fun c => c.attname)).filter
        (fun a => !(projectColumns (allCols.map (fun c => c.attname)) pkAtt mode).contains a) := by
  unfold getDeferredAttnames
  have hAtts := hydrateWireProjectedRow_attnames (projectWireCols allCols pkAtt mode) cells loaded hHyd
  rw [hAtts, projectWireCols_attnames_eq_projectColumns]

/-- Theorem 12: Custom-init / `from_db` hydration on wire-decoded attributes marks an
attribute as `DEFERRED` (`none`) if and only if it was omitted from the loaded wire set. -/
private theorem lookupLoadedAttr_isNone_iff
    (att : String) :
    ∀ (loaded : List (String × RichWireVal)),
      lookupLoadedAttr att loaded = none ↔ att ∉ loaded.map Prod.fst
  | [] => by simp [lookupLoadedAttr]
  | (k, v) :: rest => by
    simp only [lookupLoadedAttr, List.map_cons, List.mem_cons, not_or]
    by_cases heq : k = att
    · subst heq
      simp
    · have hbeq : (k == att) = false := beq_false_of_ne heq
      have hne : att ≠ k := Ne.symm heq
      simp only [hbeq, Bool.false_eq_true, ↓reduceIte, hne, not_false_eq_true, true_and]
      exact lookupLoadedAttr_isNone_iff att rest

theorem fromDbHydrateAttrs_deferred_iff
    (allAtts : List String) (loaded : List (String × RichWireVal)) (a : String)
    (hMem : a ∈ allAtts) :
    (a, none) ∈ fromDbHydrateAttrs allAtts loaded ↔ a ∈ getDeferredAttnames allAtts loaded := by
  unfold fromDbHydrateAttrs getDeferredAttnames
  simp only [List.mem_map, List.mem_filter, Prod.mk.injEq]
  constructor
  · rintro ⟨x, hx, rfl, hNone⟩
    refine ⟨hx, ?_⟩
    have hNotIn := (lookupLoadedAttr_isNone_iff x loaded).mp hNone
    simp [hNotIn]
  · rintro ⟨hx, hNotCont⟩
    refine ⟨a, hMem, rfl, ?_⟩
    have hNotIn : a ∉ loaded.map Prod.fst := by
      simpa using hNotCont
    exact (lookupLoadedAttr_isNone_iff a loaded).mpr hNotIn

/-- Theorem 13: Resolving DB parameters before wire execution preserves exact parameter count
and maps every `DeferredDbPrep` entry to its prepared wire value. -/
theorem resolveDbParams_preserves_length_and_value (params : List RawQueryParam) :
    (resolveDbParams params).length = params.length ∧
    ∀ v, resolveDbParam (.deferredDbPrep v) = resolveDbParam (.concrete v) := by
  refine ⟨?_, ?_⟩
  · simp [resolveDbParams]
  · intro v; rfl

end Stochelo
