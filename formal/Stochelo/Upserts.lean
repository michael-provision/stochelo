import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Writes

namespace Stochelo

abbrev BulkUpdateItem := Val × List (String × Val)

def applySingleRowUpdate (pkCol : String) (item : BulkUpdateItem) (rows : List Row) : List Row :=
  rows.map (fun r => if r pkCol == item.1 then applyAssignments item.2 r else r)

def applyBulkUpdateSeq (pkCol : String) (items : List BulkUpdateItem) (rows : List Row) : List Row :=
  items.foldl (fun acc item => applySingleRowUpdate pkCol item acc) rows

def applyBulkUpdateCase (pkCol : String) (items : List BulkUpdateItem) (rows : List Row) :
    List Row × Nat :=
  let updated := rows.map (fun r =>
    match items.find? (fun it => r pkCol == it.1) with
    | some (_, assigns) => applyAssignments assigns r
    | none => r)
  let affected := (rows.filter (fun r => (items.find? (fun it => r pkCol == it.1)).isSome)).length
  (updated, affected)

def applyBulkUpdateBatched (pkCol : String) (batchSize : Nat) (hPos : 0 < batchSize)
    (items : List BulkUpdateItem) (rows : List Row) : List Row :=
  (chunkList batchSize hPos items).foldl
    (fun acc batch => (applyBulkUpdateCase pkCol batch acc).1)
    rows

def renderCaseWhenPairs : List (Val × Val) → List SqlToken
  | [] => []
  | (pkVal, colVal) :: rest =>
    [.raw " WHEN ", .param pkVal, .raw " THEN ", .param colVal] ++ renderCaseWhenPairs rest

def renderBulkUpdateSetClauses (pkCol : String) (pks : List Val) :
    List (String × List Val) → List SqlToken
  | [] => []
  | [(col, vals)] =>
    [.raw s!"{quoteIdent col} = CASE {quoteIdent pkCol}"] ++
      renderCaseWhenPairs (pks.zip vals) ++ [.raw " END"]
  | (col, vals) :: rest =>
    [.raw s!"{quoteIdent col} = CASE {quoteIdent pkCol}"] ++
      renderCaseWhenPairs (pks.zip vals) ++ [.raw " END, "] ++
      renderBulkUpdateSetClauses pkCol pks rest

def renderBulkUpdateTokens (table pkCol : String) (pks : List Val)
    (fieldColumns : List (String × List Val)) : List SqlToken :=
  if pks.isEmpty || fieldColumns.isEmpty then
    []
  else
    [.raw s!"UPDATE {quoteIdent table} SET "] ++
      renderBulkUpdateSetClauses pkCol pks fieldColumns ++
      [.raw s!" WHERE {quoteIdent pkCol} IN ("] ++
      joinParamRow pks ++
      [.raw ")"]

def keysConflict (conflictCols : List String) (a b : Row) : Bool :=
  !conflictCols.isEmpty && conflictCols.all (fun c => !(a c).isNull && a c == b c)

def applyInsertIgnoreRow (conflictCols : List String) (table : List Row) (newRow : Row) :
    List Row :=
  if table.any (fun r => keysConflict conflictCols r newRow) then
    table
  else
    table ++ [newRow]

def applyInsertIgnore (conflictCols : List String) (incoming existing : List Row) : List Row :=
  incoming.foldl (applyInsertIgnoreRow conflictCols) existing

def mergeUpdateCols (updateCols : List String) (newRow oldRow : Row) : Row :=
  fun col => if updateCols.contains col then newRow col else oldRow col

def applyUpsertRow (conflictCols updateCols : List String) (table : List Row) (newRow : Row) :
    List Row :=
  if table.any (fun r => keysConflict conflictCols r newRow) then
    table.map (fun r =>
      if keysConflict conflictCols r newRow then mergeUpdateCols updateCols newRow r else r)
  else
    table ++ [newRow]

def applyUpsert (conflictCols updateCols : List String) (incoming existing : List Row) : List Row :=
  incoming.foldl (applyUpsertRow conflictCols updateCols) existing

def applyGetOrCreate (matchPred : Row → Bool) (newRow : Row) (rows : List Row) :
    List Row × Row × Bool :=
  match rows.find? matchPred with
  | some hit => (rows, hit, false)
  | none => (rows ++ [newRow], newRow, true)

def applyUpdateOrCreate (matchPred : Row → Bool) (updateDefaults : List (String × Val))
    (createRow : Row) (rows : List Row) : List Row × Row × Bool :=
  match rows.find? matchPred with
  | some hit =>
    let updatedRows := rows.map (fun r =>
      if matchPred r then applyAssignments updateDefaults r else r)
    (updatedRows, applyAssignments updateDefaults hit, false)
  | none =>
    (rows ++ [createRow], createRow, true)

structure ModelSaveRequest where
  forceInsert : Bool
  forceUpdate : Bool
  updateFieldsNonEmpty : Bool
  pkSet : Bool
  stateAdding : Bool
  pkHasDefault : Bool
  rowExistsInDb : Bool
  deriving DecidableEq, Repr

inductive ModelSaveOutcome where
  | errorInvalidForce
  | errorNoPkForUpdate
  | errorNotUpdated
  | updated
  | inserted
  deriving DecidableEq, Repr

def planModelSave (req : ModelSaveRequest) : ModelSaveOutcome :=
  if req.forceInsert && (req.forceUpdate || req.updateFieldsNonEmpty) then
    .errorInvalidForce
  else if !req.pkSet && (req.forceUpdate || req.updateFieldsNonEmpty) then
    .errorNoPkForUpdate
  else
    let effectiveForceInsert :=
      req.forceInsert || (!req.forceUpdate && req.stateAdding && req.pkHasDefault)
    if req.pkSet && !effectiveForceInsert then
      if req.rowExistsInDb then
        .updated
      else if req.forceUpdate || req.updateFieldsNonEmpty then
        .errorNotUpdated
      else
        .inserted
    else
      .inserted

structure Slice8WriteRouteRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  standardSaveAndManager : Bool
  noSaveSignals : Bool
  standardFieldPreSave : Bool
  validOptionsAndValues : Bool
  deriving DecidableEq, Repr

inductive Slice8WriteRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeSlice8Write (req : Slice8WriteRouteRequest) : Slice8WriteRouteDecision :=
  if req.supportedVendor &&
     req.concreteNonProxyModel &&
     req.standardSaveAndManager &&
     req.noSaveSignals &&
     req.standardFieldPreSave &&
     req.validOptionsAndValues then
    .native
  else
    .fallbackDjango

end Stochelo
