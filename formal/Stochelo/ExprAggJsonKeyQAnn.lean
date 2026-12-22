import Stochelo.Semantics
import Stochelo.CoverageExt

namespace Stochelo.ExprAggJsonKeyQAnn

open Stochelo

/-!
# PR 21 Formal Semantics: Expression-Argument Aggregates, `KeyTransform`/`KeyTextTransform`,
# Boolean `Q(...)` Annotations, and Alias-Shadowed `values().annotate(...)`

Executable specifications for:
1. Scalar-expression arguments inside aggregates (`Sum(f(row))`, `Max(f(row))`,
   `Min(f(row))`, `Count(f(row))` with optional `DISTINCT`, `FILTER (WHERE ...)`,
   and `COALESCE(..., default)`), plus static rejection of nested aggregates.
2. `KeyTransform` / `KeyTextTransform` / JSON-path extraction equivalence between
   SQLite (`CASE WHEN JSON_TYPE(...) ... ELSE JSON_EXTRACT(...) END`) and
   PostgreSQL (`->` / `#>` / `->>` / `#>>`), including chained paths and
   unguarded `KeyTransform` annotation filtering (`= None` vs `__isnull=True` vs `exclude`).
3. Boolean `Q(...)` and `ExpressionWrapper(Q(...), BooleanField())` 3VL evaluation
   and filtering (`filter(flag=True)`, `exclude(flag=True)`, `flag__isnull=True`).
4. Alias-shadowed `.values(...).annotate(col=Substr(col, ...))` resolution order
   (source column evaluated before output alias binding).
-/

/-! ### 1. Expression-Argument Aggregates and Nested Aggregate Rejection -/

inductive AggArgExpr (RowT : Type) where
  | scalar (fn : RowT → Option Int)
  | nestedAgg (name : String)
  | unary (op : Int → Int) (inner : AggArgExpr RowT)
  | binary (op : Int → Int → Int) (left right : AggArgExpr RowT)
  | coalesce (primary fallback : AggArgExpr RowT)

def AggArgExpr.containsNestedAgg {RowT : Type} : AggArgExpr RowT → Bool
  | .scalar _ => false
  | .nestedAgg _ => true
  | .unary _ inner => inner.containsNestedAgg
  | .binary _ l r => l.containsNestedAgg || r.containsNestedAgg
  | .coalesce a b => a.containsNestedAgg || b.containsNestedAgg

def acceptAggArg {RowT : Type} (e : AggArgExpr RowT) : Option (AggArgExpr RowT) :=
  if e.containsNestedAgg then none else some e

def evalAggArg {RowT : Type} : AggArgExpr RowT → RowT → Option Int
  | .scalar fn, r => fn r
  | .nestedAgg _, _ => none
  | .unary op inner, r => (evalAggArg inner r).map op
  | .binary op l r, row =>
    match evalAggArg l row, evalAggArg r row with
    | some a, some b => some (op a b)
    | _, _ => none
  | .coalesce a b, row =>
    match evalAggArg a row with
    | some v => some v
    | none => evalAggArg b row

inductive ExprAggKind where
  | sum (distinct : Bool)
  | max
  | min
  | count (distinct : Bool)
  deriving DecidableEq, Repr

structure ExprAggSpec (RowT : Type) where
  kind : ExprAggKind
  arg : RowT → Option Int
  rowFilter : Option (RowT → Bool)
  defaultVal : Option Int

def filterBag {RowT : Type} (rowFilter : Option (RowT → Bool)) (rows : List RowT) : List RowT :=
  match rowFilter with
  | none => rows
  | some p => rows.filter p

def collectNonNull {RowT : Type} (arg : RowT → Option Int) : List RowT → List Int
  | [] => []
  | r :: rs =>
    match arg r with
    | none => collectNonNull arg rs
    | some v => v :: collectNonNull arg rs

def dedupInts : List Int → List Int
  | [] => []
  | x :: xs => if x ∈ xs then dedupInts xs else x :: dedupInts xs

def sumInts : List Int → Option Int
  | [] => none
  | [x] => some x
  | x :: xs =>
    match sumInts xs with
    | none => some x
    | some s => some (x + s)

def maxInts : List Int → Option Int
  | [] => none
  | [x] => some x
  | x :: xs =>
    match maxInts xs with
    | none => some x
    | some m => some (if x ≥ m then x else m)

def minInts : List Int → Option Int
  | [] => none
  | [x] => some x
  | x :: xs =>
    match minInts xs with
    | none => some x
    | some m => some (if x ≤ m then x else m)

def evalExprAggRaw {RowT : Type} (kind : ExprAggKind) (arg : RowT → Option Int)
    (rows : List RowT) : Option Int :=
  let vals := collectNonNull arg rows
  match kind with
  | .sum false => sumInts vals
  | .sum true => sumInts (dedupInts vals)
  | .max => maxInts vals
  | .min => minInts vals
  | .count false => some (Int.ofNat vals.length)
  | .count true => some (Int.ofNat (dedupInts vals).length)

def applyAggDefault (raw : Option Int) (defaultVal : Option Int) : Option Int :=
  match raw with
  | some v => some v
  | none => defaultVal

def evalExprAggBag {RowT : Type} (spec : ExprAggSpec RowT) (rows : List RowT) : Option Int :=
  let filtered := filterBag spec.rowFilter rows
  let raw := evalExprAggRaw spec.kind spec.arg filtered
  match spec.kind with
  | .count _ => raw
  | _ => applyAggDefault raw spec.defaultVal

def evalGroupByExprAgg {KeyT RowT : Type} (spec : ExprAggSpec RowT)
    (groups : List (KeyT × List RowT)) : List (KeyT × Option Int) :=
  groups.map (fun (k, bucket) => (k, evalExprAggBag spec bucket))

/-! ### 2. `KeyTransform` / `KeyTextTransform` SQLite vs PostgreSQL Equivalence -/

inductive DecodedJson where
  | pyBool (b : Bool)
  | pyInt (n : Int)
  | pyStr (s : String)
  | pyArr (items : List JsonVal)
  | pyObj (entries : List (String × JsonVal))
  deriving Repr

/-- Decoded Python value produced by `JSONField.from_db_value` on a `KeyTransform` result:
both SQL `NULL` (missing key / NULL column) and JSON `null` decode to Python `None`. -/
def decodeJsonVal : JsonVal → Option DecodedJson
  | .jNull => none
  | .jBool b => some (.pyBool b)
  | .jInt n => some (.pyInt n)
  | .jStr s => some (.pyStr s)
  | .jArr xs => some (.pyArr xs)
  | .jObj es => some (.pyObj es)

/-- Raw value returned by SQLite's `CASE WHEN JSON_TYPE(...) IN ('null','false','true')
THEN JSON_TYPE(...) ELSE JSON_EXTRACT(...) END`. -/
inductive SqliteExtractRaw where
  | sqlNull
  | rawTypeStr (s : String)
  | rawInt (n : Int)
  | rawStr (s : String)
  | rawJsonArr (items : List JsonVal)
  | rawJsonObj (entries : List (String × JsonVal))
  deriving Repr

def sqliteCaseExtractVal : JsonVal → SqliteExtractRaw
  | .jNull => .rawTypeStr "null"
  | .jBool true => .rawTypeStr "true"
  | .jBool false => .rawTypeStr "false"
  | .jInt n => .rawInt n
  | .jStr s => .rawStr s
  | .jArr xs => .rawJsonArr xs
  | .jObj es => .rawJsonObj es

def evalSqliteRawExtract (path : List JsonStep) (col : Option JsonVal) : SqliteExtractRaw :=
  match col.bind (evalJsonPath path) with
  | none => .sqlNull
  | some v => sqliteCaseExtractVal v

/-- Django `JSONField.from_db_value` decoding applied to `KeyTransform` on SQLite. -/
def fromDbValueSqlite : SqliteExtractRaw → Option DecodedJson
  | .sqlNull => none
  | .rawTypeStr "null" => none
  | .rawTypeStr "true" => some (.pyBool true)
  | .rawTypeStr "false" => some (.pyBool false)
  | .rawTypeStr s => some (.pyStr s)
  | .rawInt n => some (.pyInt n)
  | .rawStr s => some (.pyStr s)
  | .rawJsonArr xs => some (.pyArr xs)
  | .rawJsonObj es => some (.pyObj es)

def evalKeyTransformSqlite (path : List JsonStep) (col : Option JsonVal) : Option DecodedJson :=
  fromDbValueSqlite (evalSqliteRawExtract path col)

/-- PostgreSQL `->` / `#>` followed by `JSONField.from_db_value` decoding. -/
def evalKeyTransformPg (path : List JsonStep) (col : Option JsonVal) : Option DecodedJson :=
  (col.bind (evalJsonPath path)).bind decodeJsonVal

/-- Unified value type for `KeyTextTransform` / `KT` (raw DB result with no converter). -/
inductive KeyTextOut where
  | pyNone
  | pyText (s : String)
  | pyInt (n : Int)
  deriving DecidableEq, Repr

def jsonContainerText (serialize : JsonVal → String) : JsonVal → KeyTextOut
  | .jNull => .pyNone
  | .jBool true => .pyText "true"
  | .jBool false => .pyText "false"
  | .jInt n => .pyText (toString n)
  | .jStr s => .pyText s
  | v@(.jArr _) => .pyText (serialize v)
  | v@(.jObj _) => .pyText (serialize v)

def evalKeyTextPg (serialize : JsonVal → String) (path : List JsonStep)
    (col : Option JsonVal) : KeyTextOut :=
  match col.bind (evalJsonPath path) with
  | none => .pyNone
  | some v => jsonContainerText serialize v

def evalKeyTextSqlite (serialize : JsonVal → String) (path : List JsonStep)
    (col : Option JsonVal) : KeyTextOut :=
  match evalSqliteRawExtract path col with
  | .sqlNull => .pyNone
  | .rawTypeStr s => .pyText s
  | .rawInt n => .pyInt n
  | .rawStr s => .pyText s
  | .rawJsonArr xs => .pyText (serialize (.jArr xs))
  | .rawJsonObj es => .pyText (serialize (.jObj es))

/-- Unguarded 3VL exact comparison on a `KeyTransform` alias (`guard_col_null = false`). -/
def evalKeyTransformExact3vl (path : List JsonStep) (target : JsonVal)
    (col : Option JsonVal) : TriBool :=
  match col.bind (evalJsonPath path) with
  | none => .u
  | some v => TriBool.ofBool (jsonValEq v target)

/-- Unguarded `exclude(alias=target)` on a `KeyTransform` alias:
`NOT (alias = target)` yields `.u` on missing/SQL-NULL rows (so excluded by `WHERE`). -/
def evalKeyTransformExclude (path : List JsonStep) (target : JsonVal)
    (col : Option JsonVal) : TriBool :=
  TriBool.not (evalKeyTransformExact3vl path target col)

/-! ### 3. Boolean `Q(...)` Annotations (3VL) -/

inductive QPred (EnvT : Type) where
  | eqConst (col : EnvT → Option Int) (target : Int)
  | gtConst (col : EnvT → Option Int) (target : Int)
  | isNull (col : EnvT → Option Int) (expectNull : Bool)
  | and (l r : QPred EnvT)
  | or (l r : QPred EnvT)
  | not (inner : QPred EnvT)

def evalQPred3vl {EnvT : Type} : QPred EnvT → EnvT → TriBool
  | .eqConst col target, env =>
    match col env with
    | none => .u
    | some v => TriBool.ofBool (v == target)
  | .gtConst col target, env =>
    match col env with
    | none => .u
    | some v => TriBool.ofBool (v > target)
  | .isNull col expectNull, env =>
    TriBool.ofBool ((col env).isNone == expectNull)
  | .and l r, env => TriBool.and (evalQPred3vl l env) (evalQPred3vl r env)
  | .or l r, env => TriBool.or (evalQPred3vl l env) (evalQPred3vl r env)
  | .not inner, env => TriBool.not (evalQPred3vl inner env)

/-- SQLite integer boolean (`1`/`0`/`NULL`) coerced via `BooleanField` converter. -/
def sqliteBoolCoerce : Option Int → Option Bool
  | none => none
  | some n => some (n != 0)

def evalQPredSqliteRaw {EnvT : Type} (q : QPred EnvT) (env : EnvT) : Option Int :=
  match evalQPred3vl q env with
  | .t => some 1
  | .f => some 0
  | .u => none

def evalQAnnSqlite {EnvT : Type} (q : QPred EnvT) (env : EnvT) : Option Bool :=
  sqliteBoolCoerce (evalQPredSqliteRaw q env)

/-- PostgreSQL native boolean (`true`/`false`/`NULL`). -/
def evalQAnnPg {EnvT : Type} (q : QPred EnvT) (env : EnvT) : Option Bool :=
  match evalQPred3vl q env with
  | .t => some true
  | .f => some false
  | .u => none

/-- Filtering on a boolean `Q(...)` annotation with `guard_lhs_null = false`. -/
def filterBoolAnnEq (annVal : Option Bool) (expected : Bool) : TriBool :=
  match annVal with
  | none => .u
  | some b => TriBool.ofBool (b == expected)

def excludeBoolAnnEq (annVal : Option Bool) (expected : Bool) : TriBool :=
  TriBool.not (filterBoolAnnEq annVal expected)

def filterBoolAnnIsNull (annVal : Option Bool) (expectNull : Bool) : Bool :=
  annVal.isNone == expectNull

/-! ### 4. Alias-Shadowed `values(...).annotate(col=Substr(col, ...))` -/

abbrev ColEnv := String → Option String

def evalSubstrOpt (start len : Nat) : Option String → Option String
  | none => none
  | some s =>
    let zeroStart := start - 1
    some (String.ofList ((s.toList.drop zeroStart).take len))

structure ValuesAnnItem where
  alias : String
  evalFromBase : ColEnv → Option String

/-- Project `.values(fields).annotate(anns)`:
every annotation resolves its input strictly against the base column environment `baseEnv`
before binding its output key, and when `alias ∉ fields` it does not conflict with base fields. -/
def evalValuesAnnotate (fields : List String) (anns : List ValuesAnnItem)
    (baseEnv : ColEnv) : List (String × Option String) :=
  let fieldPairs := fields.map (fun f => (f, baseEnv f))
  let annPairs := anns.map (fun a => (a.alias, a.evalFromBase baseEnv))
  fieldPairs ++ annPairs

def lookupProjected (key : String) : List (String × Option String) → Option (Option String)
  | [] => none
  | (k, v) :: rest => if k == key then some v else lookupProjected key rest

def valuesHasConflict (selectedFields : List String) (alias : String) : Bool :=
  selectedFields.contains alias

end Stochelo.ExprAggJsonKeyQAnn
