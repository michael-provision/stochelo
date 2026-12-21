import Stochelo.NegatedAnnotation3VL

namespace Stochelo.NegatedAnnotation3VL

private theorem evalCmpOp_null_left (op : CmpOp) (rhs : Val) :
    evalCmpOp op .null rhs = .u := by
  cases op <;> rfl

private theorem evalCmpOp_null_right (op : CmpOp) (lhs : Val) :
    evalCmpOp op lhs .null = .u := by
  cases op <;> cases lhs <;> rfl

private theorem val_isNull_false_of_ne_null {v : Val} (h : v ≠ .null) :
    v.isNull = false := by
  cases v with
  | null => exact absurd rfl h
  | int _ => rfl
  | str _ => rfl
  | bool _ => rfl

private theorem triBool_and_true (x : TriBool) :
    TriBool.and x .t = x := by
  cases x <;> rfl

/-- Theorem 1: Compiling a negated annotation filter with `annotationPolicy`
(`guardLhsNull = false, guardRhsNull = false`) matches Django 6.0.11's
`if reffed_expression:` 3VL semantics for every comparison operator and operand pair. -/
theorem annotationPolicy_matches_django_exact (lhs rhs : Val) (op : CmpOp) :
    compileNegatedExprCmp lhs rhs op annotationPolicy =
      djangoNegatedAnnotationCmp lhs rhs op := by
  rfl

/-- Theorem 2: Exact 3VL separation between negated annotation filters and negated column filters
when `lhs = NULL`:
- Under `annotationPolicy`, `NOT (NULL <op> rhs)` evaluates to `.u` (`isTrue = false`, row excluded).
- Under `colVsExprPolicy`, `NOT (NULL <op> rhs AND NULL IS NOT NULL)` evaluates to `.t`
  (`isTrue = true`, row included). -/
theorem annotation_null_excluded_vs_column_null_included
    (rhs : Val) (op : CmpOp) (rhsIsNullableCol : Bool) :
    compileNegatedExprCmp .null rhs op annotationPolicy = .u ∧
    (compileNegatedExprCmp .null rhs op annotationPolicy).isTrue = false ∧
    compileNegatedExprCmp .null rhs op (colVsExprPolicy rhsIsNullableCol) = .t ∧
    (compileNegatedExprCmp .null rhs op (colVsExprPolicy rhsIsNullableCol)).isTrue = true := by
  have hNull := evalCmpOp_null_left op rhs
  cases rhsIsNullableCol <;>
    simp [compileNegatedExprCmp, annotationPolicy, colVsExprPolicy, hNull,
      Val.isNull, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]

/-- Theorem 3: Compiling a negated column-vs-expression filter with `colVsExprPolicy`
(`guardLhsNull = true, guardRhsNull = rhsIsNullableCol`) matches Django 6.0.11's
column-negation 3VL semantics for every comparison operator and operand pair. -/
theorem colVsExprPolicy_matches_django_exact
    (lhs rhs : Val) (op : CmpOp) (rhsIsNullableCol : Bool) :
    compileNegatedExprCmp lhs rhs op (colVsExprPolicy rhsIsNullableCol) =
      djangoNegatedColVsExprCmp lhs rhs op rhsIsNullableCol := by
  cases rhsIsNullableCol <;> rfl

/-- Theorem 4: Exact RHS 3VL separation for column-vs-expression negation when `lhs ≠ NULL`
and `rhs = NULL`:
- For a non-column RHS (`Subquery`, `Case`, arithmetic -> `rhsIsNullableCol = false`),
  `NOT (lhs <op> NULL AND lhs IS NOT NULL)` evaluates to `.u` (row excluded).
- For a nullable column RHS (`rhsIsNullableCol = true`),
  `NOT (lhs <op> NULL AND lhs IS NOT NULL AND rhs IS NOT NULL)` evaluates to `.t` (row included). -/
theorem colVsExpr_rhs_null_separation
    (lhs : Val) (op : CmpOp) (hLhs : lhs ≠ .null) :
    compileNegatedExprCmp lhs .null op (colVsExprPolicy false) = .u ∧
    (compileNegatedExprCmp lhs .null op (colVsExprPolicy false)).isTrue = false ∧
    compileNegatedExprCmp lhs .null op (colVsExprPolicy true) = .t ∧
    (compileNegatedExprCmp lhs .null op (colVsExprPolicy true)).isTrue = true := by
  have hNull := evalCmpOp_null_right op lhs
  cases lhs with
  | null => exact absurd rfl hLhs
  | int _ | str _ | bool _ =>
    simp [compileNegatedExprCmp, colVsExprPolicy, hNull,
      Val.isNull, TriBool.ofBool, TriBool.and, TriBool.not, TriBool.isTrue]

/-- Theorem 5: When both operands are non-null, all four guard policies agree identically
with plain `NOT (lhs <op> rhs)`. -/
theorem nonnull_operands_policy_independent
    (lhs rhs : Val) (op : CmpOp) (policy : ExprCmpGuardPolicy)
    (hLhs : lhs ≠ .null) (hRhs : rhs ≠ .null) :
    compileNegatedExprCmp lhs rhs op policy = TriBool.not (evalCmpOp op lhs rhs) := by
  have hL := val_isNull_false_of_ne_null hLhs
  have hR := val_isNull_false_of_ne_null hRhs
  cases policy with
  | mk gl gr =>
    cases gl <;> cases gr <;>
      simp [compileNegatedExprCmp, hL, hR, TriBool.ofBool, triBool_and_true]

/-- Theorem 6: Compound negated filter `~Q(col__isnull=False, ann=val)` under SQL 3VL:
1. When `col = NULL`, `col IS NOT NULL` is `.f`, so the whole negated conjunction is `.t`
   even if `ann = NULL`.
2. When `col ≠ NULL` and `ann = NULL`, exact Django semantics (`annGuardLhs = false`) yield `.u`
   (row excluded), whereas an erroneous `IS NOT NULL` guard (`annGuardLhs = true`) would yield `.t`. -/
theorem compound_negated_and_exact_3vl
    (col rhs : Val) (op : CmpOp) :
    (compileNegatedNotNullAndAnnCmp .null .null rhs op false = .t) ∧
    (col ≠ .null →
      compileNegatedNotNullAndAnnCmp col .null rhs op false = .u ∧
      compileNegatedNotNullAndAnnCmp col .null rhs op true = .t) := by
  have hNull := evalCmpOp_null_left op rhs
  constructor
  · simp [compileNegatedNotNullAndAnnCmp, hNull, Val.isNull,
      TriBool.ofBool, TriBool.and, TriBool.not]
  · intro hCol
    cases col with
    | null => exact absurd rfl hCol
    | int _ | str _ | bool _ =>
      simp [compileNegatedNotNullAndAnnCmp, hNull, Val.isNull,
        TriBool.ofBool, TriBool.and, TriBool.not]

/-- Theorem 7: Negated `ExprInList` and `ExprRange` on a nullable annotation:
1. When `vals` has at least one non-null element and `lhs = NULL`, omitting the LHS guard
   yields `.u` (exact Django annotation 3VL), while guarding yields `.t`.
2. When `vals` has no non-null elements, `NOT (IN ())` always yields `.t`.
3. For `ExprRange` with `lhs = NULL`, omitting the LHS guard yields `.u`, while guarding yields `.t`. -/
theorem annotation_inList_and_range_negated_3vl
    (vals : List Val) (lo hi : Val) :
    ((vals.filter (fun v => !v.isNull)).isEmpty = false →
      compileNegatedExprInList .null vals false = .u ∧
      compileNegatedExprInList .null vals true = .t) ∧
    ((vals.filter (fun v => !v.isNull)).isEmpty = true →
      compileNegatedExprInList .null vals false = .t) ∧
    (compileNegatedExprRange .null lo hi false = .u ∧
     compileNegatedExprRange .null lo hi true = .t) := by
  refine ⟨?_, ?_, ?_⟩
  · intro hNonEmpty
    unfold compileNegatedExprInList
    dsimp only
    rw [hNonEmpty]
    simp only [Bool.false_eq_true, ite_false, ite_true]
    have hSub :
        (vals.filter (fun v => !v.isNull)).filter (fun v => !v.isNull) =
          vals.filter (fun v => !v.isNull) := by
      induction vals with
      | nil => rfl
      | cons x xs ih =>
        cases hx : x.isNull with
        | true => simp [hx]
        | false => simp [hx]
    cases hList : vals.filter (fun v => !v.isNull) with
    | nil =>
      rw [hList] at hNonEmpty
      cases hNonEmpty
    | cons head tail =>
      rw [hList] at hSub
      unfold Val.sqlInList
      dsimp only
      rw [hSub]
      simp [Val.isNull, TriBool.ofBool, TriBool.and, TriBool.not]
  · intro hEmpty
    unfold compileNegatedExprInList
    dsimp only
    rw [hEmpty]
    rfl
  · simp [compileNegatedExprRange, Val.sqlBetween, Val.sqlGte, Val.sqlLte,
      Val.isNull, TriBool.ofBool, TriBool.and, TriBool.not]

/-- Theorem 8: Unified `RustSqliteSession` owns all Django-registered SQLite UDFs
(`REGEXP`, `django_date_extract`, `django_datetime_extract`, `django_datetime_cast_date`),
so every query routes directly over the Rust wire with zero `sqlite_custom_udf` fallbacks
and never triggers `noSuchFunction`. -/
theorem unifiedSqlite_routes_udf_directly_and_succeeds (usesCustomUdf : Bool) :
    routeSqliteWire .unifiedSession usesCustomUdf = .directWire ∧
    execSqliteDirect .unifiedSession usesCustomUdf = .ok ∧
    execSqliteRouted .unifiedSession usesCustomUdf = .ok := by
  cases usesCustomUdf <;> exact ⟨rfl, rfl, rfl⟩

/-- Theorem 9: Standalone SQLite wire pool lacks Django's Python UDF registrations, so
custom-UDF queries fall back safely to DB-API while standard queries execute directly. -/
theorem standaloneSqlite_udf_safely_falls_back :
    routeSqliteWire .standalonePool true = .fallbackDbapi ∧
    execSqliteDirect .standalonePool true = .noSuchFunction ∧
    execSqliteRouted .standalonePool true = .ok ∧
    routeSqliteWire .standalonePool false = .directWire ∧
    execSqliteDirect .standalonePool false = .ok := by
  exact ⟨rfl, rfl, rfl, rfl, rfl⟩

/-- Theorem 10: Global routing soundness for SQLite direct wire:
1. Whenever `routeSqliteWire` picks `.directWire`, direct execution never fails with `noSuchFunction`.
2. Routed execution always yields `.ok` across every session kind and UDF requirement. -/
theorem routeSqliteWire_sound_no_missing_udf
    (kind : SqliteSessionKind) (usesCustomUdf : Bool) :
    (routeSqliteWire kind usesCustomUdf = .directWire →
      execSqliteDirect kind usesCustomUdf = .ok) ∧
    execSqliteRouted kind usesCustomUdf = .ok := by
  cases kind <;> cases usesCustomUdf <;> simp [routeSqliteWire, sqliteUdfsRegistered,
    execSqliteDirect, execSqliteRouted]

end Stochelo.NegatedAnnotation3VL
