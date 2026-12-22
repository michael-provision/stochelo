import Stochelo.HotPathEquiv

namespace Stochelo

/-- Theorem 1: `fastSimpleEqLookup` compiles to the exact same raw `SqlExpr` as `Lookup.exact`
for every SQL value, including `Val.null` (`IS NULL`). -/
theorem fastSimpleEqLookup_compileLookupRaw_eq (col : String) (v : Val) :
    compileLookupRaw col (fastSimpleEqLookup v) = compileLookupRaw col (.exact v) := by
  cases v <;> rfl

/-- Theorem 2: `fastSimpleEqLookup` has the exact same 3VL unknown-returnability flag as
`Lookup.exact`, preserving nullable negation guard insertion. -/
theorem fastSimpleEqLookup_canReturnUnknown_eq (v : Val) :
    lookupCanReturnUnknown (fastSimpleEqLookup v) = lookupCanReturnUnknown (.exact v) := by
  cases v <;> rfl

/-- Theorem 3: `fastSimpleEqFilter` compiles to the exact same `SqlExpr` as `fullExactFilter`
for every table schema, negation polarity, column, and value. -/
theorem fastSimpleEqFilter_compileFilter_eq
    (schema : TableSchema) (underNeg : Bool) (col : String) (v : Val) (negate : Bool) :
    compileFilter schema underNeg (fastSimpleEqFilter col v negate) =
      compileFilter schema underNeg (fullExactFilter col v negate) := by
  cases negate <;> simp [fastSimpleEqFilter, fullExactFilter, compileFilter,
    fastSimpleEqLookup_compileLookupRaw_eq, fastSimpleEqLookup_canReturnUnknown_eq]

/-- Theorem 4: Rendered SQL tokens and extracted parameters for `fastSimpleEqFilter` are
identical to `fullExactFilter` across both SQLite and PostgreSQL dialects. -/
theorem fastSimpleEqFilter_renderTokens_eq
    (d : Dialect) (schema : TableSchema) (underNeg : Bool)
    (col : String) (v : Val) (negate : Bool) :
    renderExprTokens d schema.table (compileFilter schema underNeg (fastSimpleEqFilter col v negate)) =
      renderExprTokens d schema.table (compileFilter schema underNeg (fullExactFilter col v negate)) := by
  rw [fastSimpleEqFilter_compileFilter_eq]

/-- Theorem 5: Under SQL 3-valued logic, evaluating the compiled `fastSimpleEqFilter` produces
the exact same `TriBool` as evaluating the compiled `fullExactFilter` on every row. -/
theorem fastSimpleEqFilter_evalSql_eq
    (schema : TableSchema) (underNeg : Bool) (col : String) (v : Val) (negate : Bool) (row : Row) :
    evalSqlExpr (compileFilter schema underNeg (fastSimpleEqFilter col v negate)) row =
      evalSqlExpr (compileFilter schema underNeg (fullExactFilter col v negate)) row := by
  rw [fastSimpleEqFilter_compileFilter_eq]

/-- Theorem 6: Under Django reference semantics, `fastSimpleEqFilter` agrees with
`fullExactFilter` on every row, for both positive and negated queries. -/
theorem fastSimpleEqFilter_evalDjango_eq
    (col : String) (v : Val) (negate : Bool) (row : Row) :
    evalFilterDjango (fastSimpleEqFilter col v negate) row =
      evalFilterDjango (fullExactFilter col v negate) row := by
  cases negate <;> cases v <;> simp [fastSimpleEqFilter, fullExactFilter, fastSimpleEqLookup,
    evalFilterDjango, evalLookupTri]

/-- Theorem 7: Negated NULL filter (`exclude(col=None)`) via `fastSimpleEqFilter` evaluates to
true iff the row column is non-null (`IS NOT NULL`), matching Django without extra null guards. -/
theorem fastSimpleEqFilter_null_negated_isNotNull
    (schema : TableSchema) (col : String) (row : Row) :
    (evalSqlExpr (compileFilter schema false (fastSimpleEqFilter col .null true)) row).isTrue =
      !(row col).isNull := by
  cases h : (row col).isNull <;>
    simp [fastSimpleEqFilter, fastSimpleEqLookup, compileFilter, compileLookupRaw,
      lookupCanReturnUnknown, evalSqlExpr, TriBool.ofBool, TriBool.not, TriBool.isTrue, h]

/-- Theorem 8: Negated non-null filter (`exclude(col=v)`) on a nullable column emits the
`IS NOT NULL` 3VL guard so rows with `row col = .null` are retained (`TriBool.t`), matching Django. -/
theorem fastSimpleEqFilter_nonnull_negated_null_row_included
    (schema : TableSchema) (col : String) (v : Val) (row : Row)
    (hNullable : schema.isNullable col = true)
    (hNonNull : v ≠ .null)
    (hRowNull : row col = .null) :
    evalSqlExpr (compileFilter schema false (fastSimpleEqFilter col v true)) row = .t := by
  cases v with
  | null => contradiction
  | int n =>
    simp [fastSimpleEqFilter, fastSimpleEqLookup, compileFilter, compileLookupRaw,
      lookupCanReturnUnknown, hNullable, evalSqlExpr, hRowNull, Val.sqlEq, Val.isNull,
      TriBool.ofBool, TriBool.and, TriBool.not]
  | str s =>
    simp [fastSimpleEqFilter, fastSimpleEqLookup, compileFilter, compileLookupRaw,
      lookupCanReturnUnknown, hNullable, evalSqlExpr, hRowNull, Val.sqlEq, Val.isNull,
      TriBool.ofBool, TriBool.and, TriBool.not]
  | bool b =>
    simp [fastSimpleEqFilter, fastSimpleEqLookup, compileFilter, compileLookupRaw,
      lookupCanReturnUnknown, hNullable, evalSqlExpr, hRowNull, Val.sqlEq, Val.isNull,
      TriBool.ofBool, TriBool.and, TriBool.not]

/-- Theorem 9: Empty `order_by()` fast path produces `some []` identically to `fullSimpleOrderBy`. -/
theorem fastOrderBy_empty_eq_full
    (fields : List OrderFieldMeta) (hasAnn hasGb hasOuter : Bool) :
    fastOrderBy fields hasAnn hasGb hasOuter [] =
      fullSimpleOrderBy fields hasAnn hasGb hasOuter [] := by
  cases hasOuter <;> rfl

/-- Theorem 10: Single-field `order_by("col")` / `order_by("-col")` fast path produces the exact
same compiled `OrderColTerm` list as `fullSimpleOrderBy` whenever eligible. -/
theorem fastOrderBy_single_eq_full
    (fields : List OrderFieldMeta) (hasAnn hasGb hasOuter : Bool) (s : String) :
    fastOrderBy fields hasAnn hasGb hasOuter [.strField s] =
      fullSimpleOrderBy fields hasAnn hasGb hasOuter [.strField s] := by
  unfold fastOrderBy fullSimpleOrderBy eligibleFastSingleOrder
  cases hasOuter <;> cases hasAnn <;> cases hasGb <;> simp
  · by_cases hE : s = ""
    · simp [hE]
    · by_cases hQ : s = "?"
      · simp [hQ]
      · cases hU : hasDoubleUnderscore s
        · cases hFind : findOrderField fields (parseOrderMarker s).1 with
          | none => simp [hE, hQ]
          | some spec =>
            cases hFk : spec.isForeignKey
            · simp [hE, hQ, hFk]
            · by_cases hNm : (parseOrderMarker s).1 = spec.fieldName
              · simp [hE, hQ, hFk, hNm]
              · simp [hE, hQ, hFk, hNm]
        · simp [hE, hQ]

/-- Theorem 11: Row ordering induced by `fastOrderBy` is identical to `fullSimpleOrderBy` on every
pair of rows whenever the fast path produces a plan. -/
theorem fastOrderBy_rowOrdering_eq_full
    (fields : List OrderFieldMeta) (hasAnn hasGb hasOuter : Bool)
    (inputs : List OrderInput) (terms : List OrderColTerm) (r1 r2 : Row)
    (hFast : fastOrderBy fields hasAnn hasGb hasOuter inputs = some terms) :
    ∃ fullTerms,
      fullSimpleOrderBy fields hasAnn hasGb hasOuter inputs = some fullTerms ∧
      compareRowsByOrder terms r1 r2 = compareRowsByOrder fullTerms r1 r2 := by
  cases inputs with
  | nil =>
    rw [fastOrderBy_empty_eq_full] at hFast
    exact ⟨terms, hFast, rfl⟩
  | cons head tail =>
    cases head with
    | exprItem =>
      simp [fastOrderBy] at hFast
    | strField s =>
      cases tail with
      | nil =>
        rw [fastOrderBy_single_eq_full] at hFast
        exact ⟨terms, hFast, rfl⟩
      | cons _ _ =>
        simp [fastOrderBy] at hFast

/-- Theorem 12: An empty signal receiver list guarantees `signalHasListeners = false` for every
model sender. -/
theorem empty_receivers_no_listeners (sig : SignalSpec) (sender : String)
    (hEmpty : sig.receivers.isEmpty = true) :
    signalHasListeners sig sender = false := by
  cases sig with
  | mk rs =>
    cases rs with
    | nil => rfl
    | cons _ _ => simp at hEmpty

/-- Theorem 13: The empty-receiver short-circuit `fastSignalHasListeners` is unconditionally
equivalent to `signalHasListeners`. -/
theorem fastSignalHasListeners_eq (sig : SignalSpec) (sender : String) :
    fastSignalHasListeners sig sender = signalHasListeners sig sender := by
  cases sig with
  | mk rs =>
    cases rs with
    | nil => rfl
    | cons _ _ => rfl

/-- Theorem 14: Native hydration and fast direct create eligibility predicates are invariant under
the empty-receiver short-circuit optimization. -/
theorem signal_short_circuit_preserves_eligibility
    (customDesc stdModel stdSave autoCreated : Bool)
    (preInit postInit preSave : SignalSpec) (sender : String) :
    canHydrateNativeFast stdModel preInit postInit sender =
      canHydrateNativeFull stdModel preInit postInit sender ∧
    canFastDirectCreateFast customDesc stdModel stdSave autoCreated preInit postInit preSave sender =
      canFastDirectCreateFull customDesc stdModel stdSave autoCreated preInit postInit preSave sender := by
  simp [canHydrateNativeFast, canHydrateNativeFull,
    canFastDirectCreateFast, canFastDirectCreateFull, fastSignalHasListeners_eq]

/-- Theorem 15: Projecting a column via `F(col_ref)` (an expression with `col_ref = some col` and
`coerce_kind = none`) resolves the exact same DB-API converter and direct wire coercion tag as
projecting `Col(col)` directly, including clean fallback for custom converters. -/
theorem f_colRef_projection_equiv_to_col
    (d : WireDialect) (tz : WireTzState)
    (fieldConv : String → FieldConverterEntry)
    (fieldKind : String → WireFieldKind)
    (alias colRef : String) :
    resolveProjectionConverter fieldConv (.exprColRef alias colRef none) =
      resolveProjectionConverter fieldConv (.col colRef) ∧
    resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) =
      resolveProjectionWireCoercion d tz fieldKind (.col colRef) := by
  exact ⟨rfl, rfl⟩

/-- Theorem 16: Rich-type `F(col_ref)` projections (UUID, Date, Time, standard JSON, Binary)
decode natively with exact rich wire coercion tags, while custom converters fall back cleanly. -/
theorem f_colRef_rich_types_and_custom_fallback
    (d : WireDialect) (tz : WireTzState)
    (fieldKind : String → WireFieldKind)
    (alias colRef : String) :
    (fieldKind colRef = .uuid →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = some .uuid) ∧
    (fieldKind colRef = .date →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = some .date) ∧
    (fieldKind colRef = .time →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = some .time) ∧
    (fieldKind colRef = .json false →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = some .json) ∧
    (fieldKind colRef = .binary →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = some .bytes) ∧
    (fieldKind colRef = .customConverter →
      resolveProjectionWireCoercion d tz fieldKind (.exprColRef alias colRef none) = none) := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩ <;> intro h <;>
    simp [resolveProjectionWireCoercion, h, selectFieldWireCoercion]

end Stochelo
