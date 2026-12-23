namespace Stochelo.Wave15FastSaveCache

/-!
# Wave 15 Compiled SQL Plan Cache, Rust `fast_save`, and Rust `fast_update` Specification

Executable models for Wave 15 Branch 3:
1. Bounded compiled SQL plan cache keyed by structural plan shape (erasing scalar
   literal values while preserving every SQL-affecting flag, nullability bit, `IS NULL`
   vs `= %s` distinction, non-null `IN` list arity, dialect, ordering, slice, and
   `FOR UPDATE` lock options) paired with exact compile-time-order parameter extraction.
2. Rust `fast_save` for `Model.save()` UPDATE and INSERT paths, covering eligibility
   gating (MTI, `raw`, deferred fields, expression values, custom fields, missing PK),
   canonical non-PK column sets, `update_fields` filtering, and `auto_now` stamping.
3. Rust `fast_update` for `QuerySet.update(**kwargs)`, covering scalar kwargs, FK
   instance unwrapping, explicit `auto_now` value preservation without silent mutation
   of omitted `auto_now` columns, and clean fallback for expressions, joins, and MTI.
-/

/-! ### Part 1: Compiled SQL Plan Cache Structural Shape and Compiler Model -/

inductive W15Dialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive W15QueryMode where
  | select
  | count
  | exists_
  | first
  | aggregate (elideEmpty : Bool)
  deriving DecidableEq, Repr

inductive W15Param where
  | nullVal
  | intVal (n : Int)
  | strVal (s : String)
  | boolVal (b : Bool)
  deriving DecidableEq, Repr

def W15Param.isNull : W15Param → Bool
  | .nullVal => true
  | _ => false

inductive W15Lookup where
  | exact (p : W15Param)
  | isNull (flag : Bool)
  | gt (p : W15Param)
  | inList (vals : List W15Param)
  deriving DecidableEq, Repr

inductive W15Filter where
  | alwaysTrue
  | alwaysFalse
  | atom (col : String) (nullable : Bool) (lk : W15Lookup)
  | and_ (l r : W15Filter)
  | or_ (l r : W15Filter)
  | not_ (inner : W15Filter)
  deriving DecidableEq, Repr

structure W15OrderTerm where
  col : String
  descending : Bool
  nullsFirst : Option Bool
  deriving DecidableEq, Repr

structure W15Slice where
  start : Nat
  stop : Option Nat
  deriving DecidableEq, Repr

structure W15ForUpdate where
  nowait : Bool
  skipLocked : Bool
  noKey : Bool
  ofJoinKeys : List (Option String)
  deriving DecidableEq, Repr

structure W15Plan where
  mode : W15QueryMode
  dialect : W15Dialect
  table : String
  selectCols : List String
  filter : W15Filter
  orderBy : List W15OrderTerm
  reversed : Bool
  distinct : Bool
  slice : W15Slice
  forUpdate : Option W15ForUpdate
  deriving DecidableEq, Repr

inductive W15LookupShape where
  | exactNull
  | exactVal
  | isNull (flag : Bool)
  | gt
  | inList (nonNullLen : Nat)
  deriving DecidableEq, Repr

inductive W15FilterShape where
  | alwaysTrue
  | alwaysFalse
  | atom (col : String) (nullable : Bool) (lk : W15LookupShape)
  | and_ (l r : W15FilterShape)
  | or_ (l r : W15FilterShape)
  | not_ (inner : W15FilterShape)
  deriving DecidableEq, Repr

structure W15PlanShape where
  mode : W15QueryMode
  dialect : W15Dialect
  table : String
  selectCols : List String
  filter : W15FilterShape
  orderBy : List W15OrderTerm
  reversed : Bool
  distinct : Bool
  slice : W15Slice
  forUpdate : Option W15ForUpdate
  deriving DecidableEq, Repr

def nonNullCount (vals : List W15Param) : Nat :=
  (vals.filter (fun p => !p.isNull)).length

def lookupShape : W15Lookup → W15LookupShape
  | .exact p => if p.isNull then .exactNull else .exactVal
  | .isNull b => .isNull b
  | .gt _ => .gt
  | .inList vals => .inList (nonNullCount vals)

def filterShape : W15Filter → W15FilterShape
  | .alwaysTrue => .alwaysTrue
  | .alwaysFalse => .alwaysFalse
  | .atom col nullable lk => .atom col nullable (lookupShape lk)
  | .and_ l r => .and_ (filterShape l) (filterShape r)
  | .or_ l r => .or_ (filterShape l) (filterShape r)
  | .not_ inner => .not_ (filterShape inner)

def shapeKey (p : W15Plan) : W15PlanShape :=
  { mode := p.mode
    dialect := p.dialect
    table := p.table
    selectCols := p.selectCols
    filter := filterShape p.filter
    orderBy := p.orderBy
    reversed := p.reversed
    distinct := p.distinct
    slice := p.slice
    forUpdate := p.forUpdate }

def repeatPlaceholders : Nat → String
  | 0 => ""
  | 1 => "%s"
  | n + 1 => "%s, " ++ repeatPlaceholders n

def lookupCanReturnUnknown : W15Lookup → Bool
  | .exact p => !p.isNull
  | .isNull _ => false
  | .gt _ => true
  | .inList vals => nonNullCount vals > 0

def lookupShapeCanReturnUnknown : W15LookupShape → Bool
  | .exactNull => false
  | .exactVal => true
  | .isNull _ => false
  | .gt => true
  | .inList n => n > 0

def compileLookupSql (col : String) : W15Lookup → String
  | .exact p => if p.isNull then col ++ " IS NULL" else col ++ " = %s"
  | .isNull true => col ++ " IS NULL"
  | .isNull false => col ++ " IS NOT NULL"
  | .gt _ => col ++ " > %s"
  | .inList vals =>
    let n := nonNullCount vals
    if n == 0 then "1 = 0" else col ++ " IN (" ++ repeatPlaceholders n ++ ")"

def compileLookupParams : W15Lookup → List W15Param
  | .exact p => if p.isNull then [] else [p]
  | .isNull _ => []
  | .gt p => [p]
  | .inList vals => vals.filter (fun p => !p.isNull)

def compileFilterSql (underNeg : Bool) : W15Filter → String
  | .alwaysTrue => "1 = 1"
  | .alwaysFalse => "1 = 0"
  | .atom col nullable lk =>
    let base := compileLookupSql col lk
    if underNeg && nullable && lookupCanReturnUnknown lk then
      "(" ++ base ++ " AND " ++ col ++ " IS NOT NULL)"
    else
      base
  | .and_ l r => "(" ++ compileFilterSql underNeg l ++ " AND " ++ compileFilterSql underNeg r ++ ")"
  | .or_ l r => "(" ++ compileFilterSql underNeg l ++ " OR " ++ compileFilterSql underNeg r ++ ")"
  | .not_ inner => "NOT (" ++ compileFilterSql true inner ++ ")"

def compileFilterParams : W15Filter → List W15Param
  | .alwaysTrue => []
  | .alwaysFalse => []
  | .atom _ _ lk => compileLookupParams lk
  | .and_ l r => compileFilterParams l ++ compileFilterParams r
  | .or_ l r => compileFilterParams l ++ compileFilterParams r
  | .not_ inner => compileFilterParams inner

def renderSelectCols : List String → String
  | [] => "*"
  | [c] => c
  | c :: cs => c ++ ", " ++ renderSelectCols cs

def renderOrderTerm (reversed : Bool) (t : W15OrderTerm) : String :=
  let desc := t.descending != reversed
  let dir := if desc then " DESC" else " ASC"
  let nulls :=
    match t.nullsFirst with
    | none => ""
    | some nf => if nf != reversed then " NULLS FIRST" else " NULLS LAST"
  t.col ++ dir ++ nulls

def renderOrderBy (reversed : Bool) : List W15OrderTerm → String
  | [] => ""
  | terms => " ORDER BY " ++ String.intercalate ", " (terms.map (renderOrderTerm reversed))

def renderSlice (d : W15Dialect) (s : W15Slice) : String :=
  let limPart :=
    match s.stop with
    | some stop => " LIMIT " ++ toString (stop - s.start)
    | none =>
      if s.start > 0 && d == .sqlite then " LIMIT -1" else ""
  let offPart := if s.start > 0 then " OFFSET " ++ toString s.start else ""
  limPart ++ offPart

def renderForUpdate (d : W15Dialect) : Option W15ForUpdate → String
  | none => ""
  | some fu =>
    match d with
    | .sqlite => ""
    | .postgres =>
      let head := if fu.noKey then " FOR NO KEY UPDATE" else " FOR UPDATE"
      let ofPart :=
        if fu.ofJoinKeys.isEmpty then ""
        else " OF " ++ toString fu.ofJoinKeys.length
      let tail :=
        if fu.nowait then " NOWAIT"
        else if fu.skipLocked then " SKIP LOCKED"
        else ""
      head ++ ofPart ++ tail

def compileSql (p : W15Plan) : String :=
  let head :=
    match p.mode with
    | .select =>
      (if p.distinct then "SELECT DISTINCT " else "SELECT ") ++ renderSelectCols p.selectCols
    | .first =>
      (if p.distinct then "SELECT DISTINCT " else "SELECT ") ++ renderSelectCols p.selectCols
    | .count => "SELECT COUNT(*)"
    | .exists_ => "SELECT 1"
    | .aggregate elideEmpty =>
      "SELECT AGG(" ++ toString elideEmpty ++ ") " ++ renderSelectCols p.selectCols
  let fromClause := " FROM " ++ p.table
  let whereClause := " WHERE " ++ compileFilterSql false p.filter
  let orderClause := renderOrderBy p.reversed p.orderBy
  let sliceClause := renderSlice p.dialect p.slice
  let lockClause := renderForUpdate p.dialect p.forUpdate
  head ++ fromClause ++ whereClause ++ orderClause ++ sliceClause ++ lockClause

def compileParams (p : W15Plan) : List W15Param :=
  compileFilterParams p.filter

def extractLookupParams : W15Lookup → List W15Param
  | .exact p => if p.isNull then [] else [p]
  | .isNull _ => []
  | .gt p => [p]
  | .inList vals => vals.filter (fun p => !p.isNull)

def extractFilterParams : W15Filter → List W15Param
  | .alwaysTrue => []
  | .alwaysFalse => []
  | .atom _ _ lk => extractLookupParams lk
  | .and_ l r => extractFilterParams l ++ extractFilterParams r
  | .or_ l r => extractFilterParams l ++ extractFilterParams r
  | .not_ inner => extractFilterParams inner

def extractParams (p : W15Plan) : List W15Param :=
  extractFilterParams p.filter

/-! ### Part 2: Rust `fast_save` Equivalence Model -/

structure SaveFieldSpec where
  name : String
  column : String
  isPk : Bool
  isAutoNow : Bool
  isAutoNowAdd : Bool
  deriving DecidableEq, Repr

inductive InstanceVal where
  | scalar (v : Int)
  | noneVal
  | deferred
  | exprVal
  | dbDefault
  deriving DecidableEq, Repr

structure SaveFlags where
  isMti : Bool
  raw : Bool
  hasFileField : Bool
  hasCustomField : Bool
  deriving DecidableEq, Repr

structure SaveUpdatePlan where
  pkColumn : String
  pkParam : Int
  assignments : List (String × Option Int)
  stampedCols : List String
  deriving DecidableEq, Repr

structure SaveInsertPlan where
  includePk : Bool
  assignments : List (String × Option Int)
  stampedCols : List String
  deriving DecidableEq, Repr

def isSaveEligible (flags : SaveFlags) : Bool :=
  !flags.isMti && !flags.raw && !flags.hasFileField && !flags.hasCustomField

def canonicalUpdateFields
    (fields : List SaveFieldSpec)
    (updateFields : Option (List String)) : Option (List SaveFieldSpec) :=
  let nonPk := fields.filter (fun f => !f.isPk)
  match updateFields with
  | none =>
    if nonPk.isEmpty then none else some nonPk
  | some req =>
    if req.isEmpty then none
    else if req.all (fun nm => nonPk.any (fun f => f.name == nm)) then
      let selected := nonPk.filter (fun f => req.contains f.name)
      if selected.isEmpty then none else some selected
    else
      none

def extractOneUpdateCol
    (isFullUpdate : Bool)
    (instVals : String → InstanceVal)
    (nowTs : Int)
    (f : SaveFieldSpec) : Option ((String × Option Int) × Bool) :=
  if f.isAutoNow then
    if isFullUpdate && instVals f.name == .deferred then
      none
    else
      some ((f.column, some nowTs), true)
  else
    match instVals f.name with
    | .scalar v => some ((f.column, some v), false)
    | .noneVal => some ((f.column, none), false)
    | .deferred => none
    | .exprVal => none
    | .dbDefault => none

def extractUpdateCols
    (isFullUpdate : Bool)
    (instVals : String → InstanceVal)
    (nowTs : Int) : List SaveFieldSpec → Option (List (String × Option Int) × List String)
  | [] => some ([], [])
  | f :: fs =>
    match extractOneUpdateCol isFullUpdate instVals nowTs f,
          extractUpdateCols isFullUpdate instVals nowTs fs with
    | some (pair, stamped), some (restPairs, restStamped) =>
      let st := if stamped then f.column :: restStamped else restStamped
      some (pair :: restPairs, st)
    | _, _ => none

def fastSaveUpdate
    (flags : SaveFlags)
    (pkCol : String)
    (fields : List SaveFieldSpec)
    (pkVal : InstanceVal)
    (instVals : String → InstanceVal)
    (updateFields : Option (List String))
    (nowTs : Int) : Option SaveUpdatePlan :=
  if !isSaveEligible flags then
    none
  else
    match pkVal with
    | .scalar pk =>
      match canonicalUpdateFields fields updateFields with
      | none => none
      | some targetFields =>
        match extractUpdateCols updateFields.isNone instVals nowTs targetFields with
        | none => none
        | some (assigns, stamped) =>
          some { pkColumn := pkCol, pkParam := pk, assignments := assigns, stampedCols := stamped }
    | _ => none

def djangoSaveUpdate
    (pkCol : String)
    (fields : List SaveFieldSpec)
    (pkVal : InstanceVal)
    (instVals : String → InstanceVal)
    (updateFields : Option (List String))
    (nowTs : Int) : Option SaveUpdatePlan :=
  match pkVal with
  | .scalar pk =>
    match canonicalUpdateFields fields updateFields with
    | none => none
    | some targetFields =>
      match extractUpdateCols updateFields.isNone instVals nowTs targetFields with
      | none => none
      | some (assigns, stamped) =>
        some { pkColumn := pkCol, pkParam := pk, assignments := assigns, stampedCols := stamped }
  | _ => none

def extractOneInsertCol
    (instVals : String → InstanceVal)
    (nowTs : Int)
    (f : SaveFieldSpec) : Option ((String × Option Int) × Bool) :=
  if f.isAutoNow || f.isAutoNowAdd then
    some ((f.column, some nowTs), true)
  else
    match instVals f.name with
    | .scalar v => some ((f.column, some v), false)
    | .noneVal => some ((f.column, none), false)
    | .deferred => none
    | .exprVal => none
    | .dbDefault => none

def extractInsertCols
    (instVals : String → InstanceVal)
    (nowTs : Int) : List SaveFieldSpec → Option (List (String × Option Int) × List String)
  | [] => some ([], [])
  | f :: fs =>
    match extractOneInsertCol instVals nowTs f,
          extractInsertCols instVals nowTs fs with
    | some (pair, stamped), some (restPairs, restStamped) =>
      let st := if stamped then f.column :: restStamped else restStamped
      some (pair :: restPairs, st)
    | _, _ => none

def fastSaveInsert
    (flags : SaveFlags)
    (fields : List SaveFieldSpec)
    (includePk : Bool)
    (instVals : String → InstanceVal)
    (nowTs : Int) : Option SaveInsertPlan :=
  if !isSaveEligible flags then
    none
  else
    let targetFields := if includePk then fields else fields.filter (fun f => !f.isPk)
    match extractInsertCols instVals nowTs targetFields with
    | none => none
    | some (assigns, stamped) =>
      some { includePk := includePk, assignments := assigns, stampedCols := stamped }

/-! ### Part 3: Rust `fast_update` (`QuerySet.update(**kwargs)`) Model -/

inductive UpdateKwargVal where
  | scalar (v : Int)
  | noneVal
  | fkInstance (pk : Int)
  | exprVal
  | invalidVal
  deriving DecidableEq, Repr

structure UpdateFlags where
  isMti : Bool
  hasJoins : Bool
  hasCustomField : Bool
  deriving DecidableEq, Repr

structure FastUpdatePlan where
  emptyShortCircuit : Bool
  assignments : List (String × Option Int)
  whereSql : String
  whereParams : List W15Param
  deriving DecidableEq, Repr

def isFastUpdateEligible (flags : UpdateFlags) : Bool :=
  !flags.isMti && !flags.hasJoins && !flags.hasCustomField

def findFieldByName (fields : List SaveFieldSpec) (nm : String) : Option SaveFieldSpec :=
  fields.find? (fun f => f.name == nm)

def resolveUpdateKwargs
    (fields : List SaveFieldSpec) :
    List (String × UpdateKwargVal) → Option (List (String × Option Int))
  | [] => some []
  | (nm, val) :: rest =>
    match findFieldByName fields nm, resolveUpdateKwargs fields rest with
    | some spec, some restAssigns =>
      if restAssigns.any (fun p => p.1 == spec.column) then
        none
      else
        match val with
        | .scalar v => some ((spec.column, some v) :: restAssigns)
        | .noneVal => some ((spec.column, none) :: restAssigns)
        | .fkInstance pk => some ((spec.column, some pk) :: restAssigns)
        | .exprVal => none
        | .invalidVal => none
    | _, _ => none

def fastUpdatePrepare
    (flags : UpdateFlags)
    (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (whereFilter : W15Filter)
    (forceEmpty : Bool) : Option FastUpdatePlan :=
  if !isFastUpdateEligible flags then
    none
  else if kwargs.isEmpty then
    some { emptyShortCircuit := true, assignments := [], whereSql := "", whereParams := [] }
  else
    match resolveUpdateKwargs fields kwargs with
    | none => none
    | some assigns =>
      if forceEmpty || whereFilter == .alwaysFalse then
        some { emptyShortCircuit := true, assignments := [], whereSql := "", whereParams := [] }
      else
        some
          { emptyShortCircuit := false
            assignments := assigns
            whereSql := compileFilterSql false whereFilter
            whereParams := extractFilterParams whereFilter }

def djangoQuerySetUpdate
    (fields : List SaveFieldSpec)
    (kwargs : List (String × UpdateKwargVal))
    (whereFilter : W15Filter)
    (forceEmpty : Bool) : Option FastUpdatePlan :=
  if kwargs.isEmpty then
    some { emptyShortCircuit := true, assignments := [], whereSql := "", whereParams := [] }
  else
    match resolveUpdateKwargs fields kwargs with
    | none => none
    | some assigns =>
      if forceEmpty || whereFilter == .alwaysFalse then
        some { emptyShortCircuit := true, assignments := [], whereSql := "", whereParams := [] }
      else
        some
          { emptyShortCircuit := false
            assignments := assigns
            whereSql := compileFilterSql false whereFilter
            whereParams := compileFilterParams whereFilter }

end Stochelo.Wave15FastSaveCache
