import Stochelo.Semantics

namespace Stochelo.NegatedAnnotation3VL

/-- Comparison operators compiled through `FilterNode::ExprCmp`. -/
inductive CmpOp where
  | eq
  | gt
  | gte
  | lt
  | lte
  deriving DecidableEq, Repr

/-- SQL three-valued evaluation for scalar comparison operators. -/
def evalCmpOp : CmpOp → Val → Val → TriBool
  | .eq, a, b => Val.sqlEq a b
  | .gt, a, b => Val.sqlGt a b
  | .gte, a, b => Val.sqlGte a b
  | .lt, a, b => Val.sqlLt a b
  | .lte, a, b => Val.sqlLte a b

/-- Null-guard policy attached to `FilterNode::ExprCmp` under SQL negation.
`guardLhsNull` controls whether `AND lhs IS NOT NULL` is conjoined before `NOT (...)`;
`guardRhsNull` controls whether `AND rhs IS NOT NULL` is conjoined before `NOT (...)`. -/
structure ExprCmpGuardPolicy where
  guardLhsNull : Bool
  guardRhsNull : Bool
  deriving DecidableEq, Repr

/-- Exact Django 6.0.11 policy for annotation / referenced-expression filters
(`query.py`: `if reffed_expression:` returns without adding any `IS NOT NULL` guard). -/
def annotationPolicy : ExprCmpGuardPolicy :=
  { guardLhsNull := false, guardRhsNull := false }

/-- Exact Django 6.0.11 policy for column-vs-expression filters (`query.py`:
always guards a nullable LHS column, and guards RHS iff RHS is a nullable `Col`). -/
def colVsExprPolicy (rhsIsNullableCol : Bool) : ExprCmpGuardPolicy :=
  { guardLhsNull := true, guardRhsNull := rhsIsNullableCol }

/-- Evaluate `NOT (<expr_cmp>)` compiled with `policy` under SQL 3VL. -/
def compileNegatedExprCmp
    (lhs rhs : Val) (op : CmpOp) (policy : ExprCmpGuardPolicy) : TriBool :=
  let base := evalCmpOp op lhs rhs
  let withLhs :=
    if policy.guardLhsNull then
      TriBool.and base (TriBool.ofBool (!lhs.isNull))
    else
      base
  let withRhs :=
    if policy.guardRhsNull then
      TriBool.and withLhs (TriBool.ofBool (!rhs.isNull))
    else
      withLhs
  TriBool.not withRhs

/-- Reference Django 6.0.11 evaluation of a negated annotation comparison: `NOT (lhs <op> rhs)`. -/
def djangoNegatedAnnotationCmp (lhs rhs : Val) (op : CmpOp) : TriBool :=
  TriBool.not (evalCmpOp op lhs rhs)

/-- Reference Django 6.0.11 evaluation of a negated column-vs-expression comparison:
`NOT (lhs <op> rhs AND lhs IS NOT NULL [AND rhs IS NOT NULL])`. -/
def djangoNegatedColVsExprCmp
    (lhs rhs : Val) (op : CmpOp) (rhsIsNullableCol : Bool) : TriBool :=
  let base := TriBool.and (evalCmpOp op lhs rhs) (TriBool.ofBool (!lhs.isNull))
  let guarded :=
    if rhsIsNullableCol then
      TriBool.and base (TriBool.ofBool (!rhs.isNull))
    else
      base
  TriBool.not guarded

/-- Compound negated conjunction `~Q(col__isnull=False, ann=val)` under a given guard policy
for the annotation comparison arm (`NOT (col IS NOT NULL AND <ann_cmp>)`). -/
def compileNegatedNotNullAndAnnCmp
    (col ann rhs : Val) (op : CmpOp) (annGuardLhs : Bool) : TriBool :=
  let colCheck := TriBool.ofBool (!col.isNull)
  let cmpBase := evalCmpOp op ann rhs
  let cmpArm :=
    if annGuardLhs then
      TriBool.and cmpBase (TriBool.ofBool (!ann.isNull))
    else
      cmpBase
  TriBool.not (TriBool.and colCheck cmpArm)

/-- Evaluate negated `ExprInList` (`NOT (<lhs> IN vals [AND <lhs> IS NOT NULL])`). -/
def compileNegatedExprInList (lhs : Val) (vals : List Val) (guardLhsNull : Bool) : TriBool :=
  let nonNulls := vals.filter (fun v => !v.isNull)
  if nonNulls.isEmpty then
    TriBool.not .f
  else
    let base := Val.sqlInList lhs nonNulls
    let guarded :=
      if guardLhsNull then
        TriBool.and base (TriBool.ofBool (!lhs.isNull))
      else
        base
    TriBool.not guarded

/-- Evaluate negated `ExprRange` (`NOT (<lhs> BETWEEN lo AND hi [AND <lhs> IS NOT NULL])`). -/
def compileNegatedExprRange (lhs lo hi : Val) (guardLhsNull : Bool) : TriBool :=
  let base := Val.sqlBetween lhs lo hi
  let guarded :=
    if guardLhsNull then
      TriBool.and base (TriBool.ofBool (!lhs.isNull))
    else
      base
  TriBool.not guarded

/-- Classification of SQLite direct-wire execution sessions:
- `standalonePool`: independent connection pool that does not register Django Python UDFs.
- `unifiedSession`: shared `RustSqliteSession` opened by `stochelo.backends.sqlite3`,
  where `DatabaseWrapper.get_new_connection` invokes Django's `register_functions(conn)`. -/
inductive SqliteSessionKind where
  | standalonePool
  | unifiedSession
  deriving DecidableEq, Repr

/-- Whether Django's SQLite UDFs (`REGEXP`, `django_date_extract`,
`django_datetime_extract`, `django_datetime_cast_date`) are registered on the session. -/
def sqliteUdfsRegistered : SqliteSessionKind → Bool
  | .standalonePool => false
  | .unifiedSession => true

/-- Routing decision for SQLite direct wire execution. -/
inductive SqliteWireRoute where
  | directWire
  | fallbackDbapi
  deriving DecidableEq, Repr

/-- Exact SQLite direct-wire routing predicate matching `wire.py`:
only skip custom-UDF queries when `unified_session is None` (standalone pool). -/
def routeSqliteWire (kind : SqliteSessionKind) (usesCustomUdf : Bool) : SqliteWireRoute :=
  if usesCustomUdf && !sqliteUdfsRegistered kind then
    .fallbackDbapi
  else
    .directWire

/-- Abstract execution outcome for direct SQLite execution on a given session kind. -/
inductive SqliteExecOutcome where
  | ok
  | noSuchFunction
  deriving DecidableEq, Repr

/-- Direct SQLite execution succeeds iff every required custom UDF is registered on the connection. -/
def execSqliteDirect (kind : SqliteSessionKind) (usesCustomUdf : Bool) : SqliteExecOutcome :=
  if usesCustomUdf && !sqliteUdfsRegistered kind then
    .noSuchFunction
  else
    .ok

/-- End-to-end execution outcome: DB-API fallback always executes on Django's connection where UDFs exist. -/
def execSqliteRouted (kind : SqliteSessionKind) (usesCustomUdf : Bool) : SqliteExecOutcome :=
  match routeSqliteWire kind usesCustomUdf with
  | .directWire => execSqliteDirect kind usesCustomUdf
  | .fallbackDbapi => .ok

end Stochelo.NegatedAnnotation3VL
