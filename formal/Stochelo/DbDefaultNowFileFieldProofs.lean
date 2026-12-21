import Stochelo.DbDefaultNowFileField

namespace Stochelo

/-- Theorem 1: Supplying an explicit value for a `db_default=Now()` column always binds that
value directly in INSERT and never omits the column. -/
theorem now_explicit_value_binds_directly
    (col : String) (isAutoPk isDt : Bool) (v : Val) :
    let spec : InsertColSpec := { colName := col, isAutoPk := isAutoPk, defaultKind := .nowExpr isDt }
    planSingleInsertCol spec (.explicit v) = .bind col v := by
  rfl

/-- Theorem 2: Omitting (`DatabaseDefault`) a non-PK Date/DateTime `db_default=Now()` column
omits it from the INSERT column list, includes it in RETURNING, and hydrates via `dbConv`. -/
theorem now_db_default_omits_and_returns
    (col : String) (dbGen : String → Val) (dbConv : String → Val → Val) :
    let spec : InsertColSpec := { colName := col, isAutoPk := false, defaultKind := .nowExpr true }
    let act := planSingleInsertCol spec .dbDefault
    act = .omitAndReturn col ∧
    plannedBoundCols [act] = [] ∧
    plannedReturningCols [act] = [col] ∧
    hydratePlannedCol dbGen dbConv act = some (col, dbConv col (dbGen col)) := by
  simp [planSingleInsertCol, plannedBoundCols, plannedReturningCols, hydratePlannedCol]

/-- Theorem 3: `db_default=None` / `Value(None)` is insert-eligible iff the field is nullable
(and not an auto PK), and binds SQL NULL on insert. -/
theorem const_null_db_default_requires_nullable (col : String) (nullable : Bool) :
    let spec : InsertColSpec := { colName := col, isAutoPk := false, defaultKind := .constNull nullable }
    (colSupportsNativeInsert spec = true ↔ nullable = true) ∧
    (nullable = true → planSingleInsertCol spec .dbDefault = .bind col .null) ∧
    (nullable = false → planSingleInsertCol spec .dbDefault = .fallback) := by
  cases nullable <;> simp [colSupportsNativeInsert, planSingleInsertCol]

/-- Theorem 4: For every column specification and input, Stochelo's planned INSERT + RETURNING
hydration matches Django's exact INSERT + RETURNING semantics. -/
theorem insert_col_plan_matches_django
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (spec : InsertColSpec)
    (inp : InsertInputVal) :
    hydratePlannedCol dbGen dbConv (planSingleInsertCol spec inp) =
      djangoInsertColResult dbGen dbConv spec inp := by
  cases inp with
  | explicit v => rfl
  | dbDefault =>
    cases hPk : spec.isAutoPk with
    | true => simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk]
    | false =>
      cases hDef : spec.defaultKind with
      | none => simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk, hDef]
      | constLit c => simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk, hDef]
      | constNull n =>
        cases n <;> simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk, hDef]
      | nowExpr dt =>
        cases dt <;> simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk, hDef]
      | otherExpr => simp [planSingleInsertCol, hydratePlannedCol, djangoInsertColResult, hPk, hDef]

/-- Theorem 5: Row-level equivalence across arbitrary lists of columns (including auto PK,
literal defaults, `db_default=None`, and `db_default=Now()`). -/
theorem insert_row_plan_matches_django
    (dbGen : String → Val)
    (dbConv : String → Val → Val)
    (specs : List (InsertColSpec × InsertInputVal)) :
    hydratePlannedRow dbGen dbConv specs = djangoInsertRowResult dbGen dbConv specs := by
  unfold hydratePlannedRow djangoInsertRowResult
  induction specs with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.mapM_cons]
    rw [insert_col_plan_matches_django, ih]

/-- Theorem 6: When every column in a table is omitted (e.g. auto PK plus `db_default=Now()`
columns only), `usesDefaultValuesSql` holds (`DEFAULT VALUES`) and all columns are returned. -/
theorem all_omitted_uses_default_values (cols : List String) :
    let plan := cols.map InsertColAction.omitAndReturn
    usesDefaultValuesSql plan = true ∧ plannedReturningCols plan = cols := by
  induction cols with
  | nil => simp [usesDefaultValuesSql, plannedBoundCols, plannedReturningCols]
  | cons c cs ih =>
    rcases ih with ⟨hDef, hRet⟩
    simp only [usesDefaultValuesSql, plannedBoundCols, plannedReturningCols, List.map_cons,
      List.filterMap_cons] at hDef hRet ⊢
    exact ⟨hDef, congrArg (c :: ·) hRet⟩

/-- Theorem 7: `FileField` write guard soundness. Whenever `stocheloFileWriteGuard` returns
`some dbVal`, Django performs a pure DB bind of `dbVal` with no storage write and no `FieldError`. -/
theorem file_guard_sound_implies_pure_bind
    (ctx : FileWriteContext) (inp : FileWriteInput) (dbVal : Option String)
    (hGuard : stocheloFileWriteGuard ctx inp = some dbVal) :
    djangoFileWriteAction ctx inp = .pureDbBind dbVal := by
  cases ctx <;> cases inp with
  | nullVal =>
    simp [stocheloFileWriteGuard] at hGuard
    subst hGuard
    rfl
  | strPath p =>
    simp [stocheloFileWriteGuard] at hGuard
    subst hGuard
    rfl
  | committedFieldFile name hasFile =>
    cases name <;> cases hasFile <;> simp [stocheloFileWriteGuard] at hGuard
    · subst hGuard; rfl
    · subst hGuard; rfl
    · subst hGuard; rfl
  | uncommittedFieldFile name hasFile =>
    simp [stocheloFileWriteGuard] at hGuard
  | rawUploadFile name =>
    simp [stocheloFileWriteGuard] at hGuard

/-- Theorem 8: Every uncommitted `FieldFile`, raw uploaded file, or unnamed open `FieldFile`
is rejected by `stocheloFileWriteGuard`, forcing safe fallback to Django storage `save` or `FieldError`. -/
theorem file_guard_rejects_uncommitted_and_unnamed
    (ctx : FileWriteContext) (name : Option String) (hasFile : Bool) :
    stocheloFileWriteGuard ctx (.uncommittedFieldFile name hasFile) = none ∧
    stocheloFileWriteGuard ctx (.rawUploadFile name) = none ∧
    stocheloFileWriteGuard ctx (.committedFieldFile none true) = none := by
  cases ctx <;> exact ⟨rfl, rfl, rfl⟩

/-- Theorem 9: `None` on `FileField` binds empty string `""` in `save`/`create`/`bulk_create`/
`bulk_update` and SQL `NULL` in `QuerySet.update`, matching Django 6.0.11. -/
theorem file_null_save_vs_update_parity :
    stocheloFileWriteGuard .saveOrCreate .nullVal = some (some "") ∧
    stocheloFileWriteGuard .querysetUpdate .nullVal = some none ∧
    djangoFileWriteAction .saveOrCreate .nullVal = .pureDbBind (some "") ∧
    djangoFileWriteAction .querysetUpdate .nullVal = .pureDbBind none := by
  exact ⟨rfl, rfl, rfl, rfl⟩

/-- Theorem 10: Hybrid direct-wire cell equivalence. Applying a custom field converter after
Rust wire decoding produces the exact same result as DBAPI decoding plus converter application. -/
theorem hybrid_wire_cell_matches_dbapi
    (convEnv : Nat → RichWireVal → RichWireVal)
    (kind : HybridColKind)
    (raw : RawWireCell) :
    execHybridWireCell convEnv kind raw = execDbapiCell convEnv kind raw := by
  cases kind with
  | wireNative tag =>
    unfold execHybridWireCell execDbapiCell hybridColRustTag
    cases h : decodeRichWireCell tag raw <;> simp [h, applyOptionalConv]
  | customConverted rawTag cid =>
    unfold execHybridWireCell execDbapiCell hybridColRustTag
    cases h : decodeRichWireCell rawTag raw <;> simp [h, applyOptionalConv]
  | unsupported =>
    rfl

/-- Theorem 11: Hybrid direct-wire row equivalence across arbitrary mixed projections of
standard wire-coerced columns and custom-converter columns. -/
theorem hybrid_wire_row_matches_dbapi
    (convEnv : Nat → RichWireVal → RichWireVal)
    (cols : List (HybridColKind × RawWireCell)) :
    execHybridWireRow convEnv cols = execDbapiRow convEnv cols := by
  unfold execHybridWireRow execDbapiRow
  induction cols with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.mapM_cons]
    rw [hybrid_wire_cell_matches_dbapi, ih]

/-- Theorem 12: Multi-row hybrid wire result equivalence. -/
theorem hybrid_wire_rows_match_dbapi
    (convEnv : Nat → RichWireVal → RichWireVal)
    (rows : List (List (HybridColKind × RawWireCell))) :
    rows.mapM (execHybridWireRow convEnv) = rows.mapM (execDbapiRow convEnv) := by
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    simp only [List.mapM_cons]
    rw [hybrid_wire_row_matches_dbapi, ih]

/-- Theorem 13: If Rust fails to decode any cell (for example, an unsupported PostgreSQL OID),
or any column is unsupported (non-UTC `USE_TZ` or custom JSON decoder), hybrid wire returns
`none` for the entire row, guaranteeing a clean fallback to DBAPI. -/
theorem hybrid_wire_clean_fallback_on_decode_none
    (convEnv : Nat → RichWireVal → RichWireVal)
    (prefixCols suffixCols : List (HybridColKind × RawWireCell))
    (k : HybridColKind) (raw : RawWireCell)
    (hFail : execHybridWireCell convEnv k raw = none) :
    execHybridWireRow convEnv (prefixCols ++ (k, raw) :: suffixCols) = none := by
  unfold execHybridWireRow
  induction prefixCols with
  | nil =>
    simp [hFail]
  | cons hd tl ih =>
    simp only [List.cons_append, List.mapM_cons]
    cases execHybridWireCell convEnv hd.1 hd.2 with
    | none => simp
    | some v => simp [ih]

/-- Theorem 14: Cascade non-PK `to_field` NULL non-matching and `SET(callable)` lazy-call guard:
a NULL `to_field` parent value matches zero children, and `SET(callable)` is invoked 0 times
when no children match and once per non-empty batch. -/
theorem cascade_to_field_null_and_set_callable_guard (childFk : Option Val) (n : Nat) :
    matchesParentTarget none childFk = false ∧
    setCallableInvocations 0 = 0 ∧
    (n > 0 → setCallableInvocations n = 1) := by
  refine ⟨rfl, rfl, ?_⟩
  intro hPos
  cases n with
  | zero => omega
  | succ _ => rfl

end Stochelo
