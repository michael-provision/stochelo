import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

def applyAssignments (assignments : List (String × Val)) (row : Row) : Row :=
  fun col =>
    match assignments.reverse.find? (fun p => p.1 == col) with
    | some (_, v) => v
    | none => row col

def applyUpdateDjango (pred : FilterNode) (assignments : List (String × Val)) (rows : List Row) :
    List Row × Nat :=
  let updated := rows.map (fun r =>
    if evalFilterDjango pred r then applyAssignments assignments r else r)
  let count := (rows.filter (fun r => evalFilterDjango pred r)).length
  (updated, count)

def evalSqlUpdate (expr : SqlExpr) (assignments : List (String × Val)) (rows : List Row) :
    List Row × Nat :=
  let updated := rows.map (fun r =>
    if (evalSqlExpr expr r).isTrue then applyAssignments assignments r else r)
  let count := (rows.filter (fun r => (evalSqlExpr expr r).isTrue)).length
  (updated, count)

def applyDeleteDjango (pred : FilterNode) (rows : List Row) : List Row × Nat :=
  let surviving := rows.filter (fun r => !(evalFilterDjango pred r))
  let deleted := (rows.filter (fun r => evalFilterDjango pred r)).length
  (surviving, deleted)

def evalSqlDelete (expr : SqlExpr) (rows : List Row) : List Row × Nat :=
  let surviving := rows.filter (fun r => !((evalSqlExpr expr r).isTrue))
  let deleted := (rows.filter (fun r => (evalSqlExpr expr r).isTrue)).length
  (surviving, deleted)

def chunkList {α : Type} (batchSize : Nat) (hPos : 0 < batchSize) : List α → List (List α)
  | [] => []
  | x :: tl =>
    have hLen : ((x :: tl).drop batchSize).length < (x :: tl).length := by
      simp only [List.length_drop, List.length_cons]
      omega
    (x :: tl).take batchSize :: chunkList batchSize hPos ((x :: tl).drop batchSize)
  termination_by xs => xs.length

def joinParamRow : List Val → List SqlToken
  | [] => []
  | [v] => [.param v]
  | v :: rest => .param v :: .raw ", " :: joinParamRow rest

def renderValueRows : List (List Val) → List SqlToken
  | [] => []
  | [r] => [.raw "("] ++ joinParamRow r ++ [.raw ")"]
  | r :: rest => [.raw "("] ++ joinParamRow r ++ [.raw "), "] ++ renderValueRows rest

def renderInsertTokens (table : String) (cols : List String) (rows : List (List Val))
    (returningCol : Option String) : List SqlToken :=
  let retSuffix :=
    match returningCol with
    | some rc => [.raw s!" RETURNING {qualifiedCol table rc}"]
    | none => []
  if cols.isEmpty then
    [.raw s!"INSERT INTO {quoteIdent table} DEFAULT VALUES"] ++ retSuffix
  else
    let colList := String.intercalate ", " (cols.map quoteIdent)
    [.raw s!"INSERT INTO {quoteIdent table} ({colList}) VALUES "] ++
      renderValueRows rows ++ retSuffix

def renderUnnestArgs : List (String × Val) → List SqlToken
  | [] => []
  | [(pgType, colArr)] => [.param colArr, .raw s!"::{pgType}[]"]
  | (pgType, colArr) :: rest =>
    [.param colArr, .raw s!"::{pgType}[], "] ++ renderUnnestArgs rest

def renderPgUnnestInsertTokens (table : String) (cols : List String)
    (typedCols : List (String × Val)) (returningCol : Option String) : List SqlToken :=
  let retSuffix :=
    match returningCol with
    | some rc => [.raw s!" RETURNING {qualifiedCol table rc}"]
    | none => []
  let colList := String.intercalate ", " (cols.map quoteIdent)
  [.raw s!"INSERT INTO {quoteIdent table} ({colList}) SELECT * FROM UNNEST("] ++
    renderUnnestArgs typedCols ++ [.raw ")"] ++ retSuffix

def renderAssignmentsTokens : List (String × Val) → List SqlToken
  | [] => []
  | [(col, v)] => [.raw s!"{quoteIdent col} = ", .param v]
  | (col, v) :: rest =>
    [.raw s!"{quoteIdent col} = ", .param v, .raw ", "] ++ renderAssignmentsTokens rest

def renderUpdateTokens (schema : TableSchema) (dialect : Dialect)
    (assignments : List (String × Val)) (filter : FilterNode) : List SqlToken :=
  let setPart := [.raw s!"UPDATE {quoteIdent schema.table} SET "] ++ renderAssignmentsTokens assignments
  match filter with
  | .alwaysTrue => setPart
  | _ =>
    let compiled := compileFilter schema false filter
    setPart ++ [.raw " WHERE "] ++ renderExprTokens dialect schema.table compiled

def renderDeleteTokens (schema : TableSchema) (dialect : Dialect) (filter : FilterNode) :
    List SqlToken :=
  let base := [.raw s!"DELETE FROM {quoteIdent schema.table}"]
  match filter with
  | .alwaysTrue => base
  | _ =>
    let compiled := compileFilter schema false filter
    base ++ [.raw " WHERE "] ++ renderExprTokens dialect schema.table compiled

inductive WriteFallbackReason where
  | unsupportedVendor
  | modelInheritanceOrProxy
  | customSaveOrInit
  | hasSignals
  | customFieldPreSaveOrDefault
  | hasCascadeOrPrivateRelations
  | slicedQuery
  | valuesQuery
  | unsupportedWriteOption
  | unsupportedFilterOrValue
  deriving DecidableEq, Repr

structure CreateRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  standardSaveAndInit : Bool
  noInitOrSaveSignals : Bool
  standardFieldPreSave : Bool
  allKwargsSupported : Bool
  deriving DecidableEq, Repr

def SupportedCreate (req : CreateRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModel = true ∧
  req.standardSaveAndInit = true ∧
  req.noInitOrSaveSignals = true ∧
  req.standardFieldPreSave = true ∧
  req.allKwargsSupported = true

inductive WriteRouteDecision where
  | native
  | fallbackDjango (reason : WriteFallbackReason)
  deriving DecidableEq, Repr

def routeCreate (req : CreateRequest) : WriteRouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModel then .fallbackDjango .modelInheritanceOrProxy
  else if !req.standardSaveAndInit then .fallbackDjango .customSaveOrInit
  else if !req.noInitOrSaveSignals then .fallbackDjango .hasSignals
  else if !req.standardFieldPreSave then .fallbackDjango .customFieldPreSaveOrDefault
  else if !req.allKwargsSupported then .fallbackDjango .unsupportedFilterOrValue
  else .native

structure BulkCreateRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  standardFieldPreSave : Bool
  noConflictUpsertOptions : Bool
  allObjectsSupported : Bool
  deriving DecidableEq, Repr

def SupportedBulkCreate (req : BulkCreateRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModel = true ∧
  req.standardFieldPreSave = true ∧
  req.noConflictUpsertOptions = true ∧
  req.allObjectsSupported = true

def routeBulkCreate (req : BulkCreateRequest) : WriteRouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModel then .fallbackDjango .modelInheritanceOrProxy
  else if !req.standardFieldPreSave then .fallbackDjango .customFieldPreSaveOrDefault
  else if !req.noConflictUpsertOptions then .fallbackDjango .unsupportedWriteOption
  else if !req.allObjectsSupported then .fallbackDjango .unsupportedFilterOrValue
  else .native

structure UpdateRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  notSliced : Bool
  filterSupported : Bool
  allAssignmentsSupported : Bool
  deriving DecidableEq, Repr

def SupportedUpdate (req : UpdateRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModel = true ∧
  req.notSliced = true ∧
  req.filterSupported = true ∧
  req.allAssignmentsSupported = true

def routeUpdate (req : UpdateRequest) : WriteRouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModel then .fallbackDjango .modelInheritanceOrProxy
  else if !req.notSliced then .fallbackDjango .slicedQuery
  else if !req.filterSupported then .fallbackDjango .unsupportedFilterOrValue
  else if !req.allAssignmentsSupported then .fallbackDjango .unsupportedFilterOrValue
  else .native

structure DeleteRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  notSliced : Bool
  notValuesQuery : Bool
  noCascadeOrPrivateRelations : Bool
  noDeleteSignals : Bool
  filterSupported : Bool
  deriving DecidableEq, Repr

def SupportedDelete (req : DeleteRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModel = true ∧
  req.notSliced = true ∧
  req.notValuesQuery = true ∧
  req.noCascadeOrPrivateRelations = true ∧
  req.noDeleteSignals = true ∧
  req.filterSupported = true

def routeDelete (req : DeleteRequest) : WriteRouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModel then .fallbackDjango .modelInheritanceOrProxy
  else if !req.notSliced then .fallbackDjango .slicedQuery
  else if !req.notValuesQuery then .fallbackDjango .valuesQuery
  else if !req.noCascadeOrPrivateRelations then .fallbackDjango .hasCascadeOrPrivateRelations
  else if !req.noDeleteSignals then .fallbackDjango .hasSignals
  else if !req.filterSupported then .fallbackDjango .unsupportedFilterOrValue
  else .native

end Stochelo
