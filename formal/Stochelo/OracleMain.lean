import Lean.Data.Json
import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Proofs
import Stochelo.Writes
import Stochelo.WriteProofs
import Stochelo.Joins
import Stochelo.JoinProofs
import Stochelo.Expressions
import Stochelo.ExprProofs
import Stochelo.MultiHop
import Stochelo.MultiHopProofs
import Stochelo.AdvancedExprs
import Stochelo.AdvancedExprProofs
import Stochelo.RichTypes
import Stochelo.RichTypesProofs
import Stochelo.Upserts
import Stochelo.UpsertsProofs
import Stochelo.RelationsCombinators
import Stochelo.RelationsCombinatorsProofs
import Stochelo.WindowsCascade
import Stochelo.WindowsCascadeProofs
import Stochelo.WireExec
import Stochelo.WireExecProofs
import Stochelo.WireV2
import Stochelo.WireV2Proofs
import Stochelo.CoverageExt
import Stochelo.CoverageExtProofs

open Lean (Json)
open Stochelo

namespace Oracle

private def jsonToVal (j : Json) : Except String Val :=
  match j with
  | .null => .ok .null
  | .bool b => .ok (.bool b)
  | .str s => .ok (.str s)
  | .num n =>
    if n.exponent == 0 then .ok (.int n.mantissa)
    else .error s!"non-integer number not supported in oracle: {n}"
  | _ => .error s!"unsupported value JSON: {j}"

private def valToJson : Val → Json
  | .null => .null
  | .bool b => .bool b
  | .str s => .str s
  | .int n => Json.num n

private def parseDialect (s : String) : Except String Dialect :=
  match s with
  | "sqlite" => .ok .sqlite
  | "postgres" => .ok .postgres
  | other => .error s!"unknown dialect: {other}"

private def parseColumn (j : Json) : Except String ColumnSchema := do
  let name ← j.getObjValAs? String "name"
  let nullable ← j.getObjValAs? Bool "nullable"
  return { name, nullable }

private def parseLookup (op : String) (valJson : Json) : Except String Lookup := do
  match op with
  | "exact" => return .exact (← jsonToVal valJson)
  | "iexact" => return .iexact (← valJson.getStr?)
  | "gt" => return .gt (← jsonToVal valJson)
  | "gte" => return .gte (← jsonToVal valJson)
  | "lt" => return .lt (← jsonToVal valJson)
  | "lte" => return .lte (← jsonToVal valJson)
  | "in" =>
    let arr ← valJson.getArr?
    let vals ← arr.toList.mapM jsonToVal
    return .inList vals
  | "isnull" => return .isNull (← valJson.getBool?)
  | "range" =>
    let arr ← valJson.getArr?
    match arr.toList with
    | [lo, hi] => return .range (← jsonToVal lo) (← jsonToVal hi)
    | _ => throw "range requires 2 elements"
  | "contains" => return .contains (← valJson.getStr?)
  | "icontains" => return .icontains (← valJson.getStr?)
  | "startswith" => return .startswith (← valJson.getStr?)
  | "istartswith" => return .istartswith (← valJson.getStr?)
  | "endswith" => return .endswith (← valJson.getStr?)
  | "iendswith" => return .iendswith (← valJson.getStr?)
  | other => throw s!"unknown lookup: {other}"

private def negatedInMatchesNull (j : Json) : Bool :=
  match j.getObjValAs? Bool "negated_in_matches_null" with
  | .ok enabled => enabled
  | .error _ => false

private def hasNullInList : Lookup → Bool
  | .inList vals => vals.any Val.isNull
  | _ => false

private partial def parseFilter (j : Json) (matchNull : Bool) (negated : Bool := false) : Except String FilterNode := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "always_true" => return .alwaysTrue
  | "always_false" => return .alwaysFalse
  | "atom" =>
    let col ← j.getObjValAs? String "col"
    let op ← j.getObjValAs? String "op"
    let valJson ← j.getObjVal? "value"
    let lk ← parseLookup op valJson
    if matchNull && negated && hasNullInList lk then
      return .or (.atom col lk) (.atom col (.isNull true))
    return .atom col lk
  | "and" =>
    let l ← parseFilter (← j.getObjVal? "left") matchNull negated
    let r ← parseFilter (← j.getObjVal? "right") matchNull negated
    return .and l r
  | "or" =>
    let l ← parseFilter (← j.getObjVal? "left") matchNull negated
    let r ← parseFilter (← j.getObjVal? "right") matchNull negated
    return .or l r
  | "not" =>
    let inner ← parseFilter (← j.getObjVal? "inner") matchNull (!negated)
    return .not inner
  | other => throw s!"unknown filter kind: {other}"

private def parseOrderTerm (j : Json) : Except String OrderTerm := do
  let col ← j.getObjValAs? String "col"
  let descending ← j.getObjValAs? Bool "descending"
  return { col, descending }

private def parseRow (j : Json) : Except String (List (String × Val)) := do
  let obj ← j.getObj?
  let mut entries : List (String × Val) := []
  for (k, v) in obj.toList do
    entries := (k, ← jsonToVal v) :: entries
  return entries

private def lookupRow (entries : List (String × Val)) (col : String) : Val :=
  match entries.find? (fun p => p.1 == col) with
  | some (_, v) => v
  | none => .null

private def compareVals (dialect : Dialect) (descending : Bool) (a b : Val) : Ordering :=
  let ord :=
    match a, b with
    | .null, .null => .eq
    | .null, _ =>
      match dialect with
      | .sqlite => if descending then .gt else .lt
      | .postgres => if descending then .lt else .gt
    | _, .null =>
      match dialect with
      | .sqlite => if descending then .lt else .gt
      | .postgres => if descending then .gt else .lt
    | _, _ =>
      let base := (Val.cmpNonNull a b).getD .eq
      if descending then
        match base with
        | .lt => .gt
        | .gt => .lt
        | .eq => .eq
      else base
  ord

private def compareRows (dialect : Dialect) (terms : List OrderTerm)
    (r1 r2 : List (String × Val)) : Ordering :=
  match terms with
  | [] => .eq
  | t :: rest =>
    match compareVals dialect t.descending (lookupRow r1 t.col) (lookupRow r2 t.col) with
    | .eq => compareRows dialect rest r1 r2
    | other => other

private def sortRows (dialect : Dialect) (terms : List OrderTerm)
    (rows : List (List (String × Val))) : List (List (String × Val)) :=
  if terms.isEmpty then rows
  else (rows.toArray.qsort (fun a b => compareRows dialect terms a b == .lt)).toList

private def applyRowEntriesUpdate (assignments : List (String × Val))
    (entries : List (String × Val)) : List (String × Val) :=
  entries.map (fun (k, v) =>
    match assignments.reverse.find? (fun p => p.1 == k) with
    | some (_, newV) => (k, newV)
    | none => (k, v))

private partial def parseJoinFilter (j : Json) (matchNull : Bool) (negated : Bool := false) : Except String JoinFilterNode := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "always_true" => return .alwaysTrue
  | "always_false" => return .alwaysFalse
  | "atom" =>
    let col ← j.getObjValAs? String "col"
    let op ← j.getObjValAs? String "op"
    let valJson ← j.getObjVal? "value"
    let lk ← parseLookup op valJson
    let cref : ColRef ←
      match j.getObjVal? "join_idx" with
      | .ok .null => pure (.base col)
      | .ok idxJson => pure (.joined (← idxJson.getNat?) col)
      | .error _ => pure (.base col)
    if matchNull && negated && hasNullInList lk then
      return .or (.atom cref lk) (.atom cref (.isNull true))
    return .atom cref lk
  | "and" =>
    let l ← parseJoinFilter (← j.getObjVal? "left") matchNull negated
    let r ← parseJoinFilter (← j.getObjVal? "right") matchNull negated
    return .and l r
  | "or" =>
    let l ← parseJoinFilter (← j.getObjVal? "left") matchNull negated
    let r ← parseJoinFilter (← j.getObjVal? "right") matchNull negated
    return .or l r
  | "not" =>
    let inner ← parseJoinFilter (← j.getObjVal? "inner") matchNull (!negated)
    return .not inner
  | other => throw s!"unknown join filter kind: {other}"

private def parseJoinSpec (j : Json) : Except String JoinSpec := do
  let fkCol ← j.getObjValAs? String "fk_col"
  let targetTable ← j.getObjValAs? String "target_table"
  let targetAlias ← j.getObjValAs? String "target_alias"
  let targetPkCol ← j.getObjValAs? String "target_pk_col"
  let fkNullable ← j.getObjValAs? Bool "fk_nullable"
  let colsJson ← (← j.getObjVal? "target_columns").getArr?
  let targetCols ← colsJson.toList.mapM parseColumn
  return {
    fkCol, targetTable, targetAlias, targetPkCol, fkNullable,
    targetSchema := { table := targetTable, columns := targetCols }
  }

private def evalJoinSelect (j : Json) : Except String Json := do
  let dialect ← parseDialect (← j.getObjValAs? String "dialect")
  let table ← j.getObjValAs? String "table"
  let colsJson ← (← j.getObjVal? "columns").getArr?
  let columns ← colsJson.toList.mapM parseColumn
  let baseSchema : TableSchema := { table, columns }
  let joinsJson ← (← j.getObjVal? "joins").getArr?
  let joinSpecs ← joinsJson.toList.mapM parseJoinSpec
  let filterNode ← parseJoinFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
  let baseRowsJson ← (← j.getObjVal? "rows").getArr?
  let baseRows ← baseRowsJson.toList.mapM parseRow
  let targetTablesJson ← (← j.getObjVal? "target_rows").getArr?
  let targetTables ← targetTablesJson.toList.mapM (fun arrJ => do
    let arr ← arrJ.getArr?
    arr.toList.mapM parseRow)
  let selectSpecsJson ← (← j.getObjVal? "select_refs").getArr?
  let selectRefs ← selectSpecsJson.toList.mapM (fun sJ => do
    let col ← sJ.getObjValAs? String "col"
    match sJ.getObjVal? "join_idx" with
    | .ok .null => pure (ColRef.base col)
    | .ok idxJ => pure (ColRef.joined (← idxJ.getNat?) col)
    | .error _ => pure (ColRef.base col))

  let joinsWithKind : List (JoinSpec × JoinKind) :=
    joinSpecs.zipIdx.map (fun (spec, idx) =>
      (spec, chooseJoinKind spec.fkNullable idx filterNode))
  let js : JoinedSchema := { baseSchema, joins := joinsWithKind }

  let lookupTargetRow (idx : Nat) (fkVal : Val) : Option (List (String × Val)) :=
    if fkVal.isNull then none
    else
      match joinSpecs[idx]?, targetTables[idx]? with
      | some spec, some tRows =>
        tRows.find? (fun tr => lookupRow tr spec.targetPkCol == fkVal)
      | _, _ => none

  let buildEnv (baseEntries : List (String × Val)) : JoinedEnv :=
    let bRow := lookupRow baseEntries
    let jFn (idx : Nat) : Option Row :=
      match joinSpecs[idx]? with
      | some spec =>
        (lookupTargetRow idx (bRow spec.fkCol)).map lookupRow
      | none => none
    (bRow, jFn)

  let envs := baseRows.map buildEnv
  let compiledExpr := compileJoinFilter js false filterNode
  let (whereSql, params) := materializeSql (renderJoinExprTokens dialect js compiledExpr)

  let matchedDjango := envs.filter (fun env => evalJoinFilterDjango filterNode env)
  let matchedSql := envs.filter (fun env => (evalJoinSqlExpr compiledExpr env).isTrue)
  let projected := matchedDjango.map (fun env =>
    Json.arr (selectRefs.map (fun cref => valToJson (evalColRef env cref))).toArray)
  let joinKindStrs := joinsWithKind.map (fun (_, k) =>
    Json.str (match k with | .inner => "INNER" | .leftOuter => "LEFT OUTER"))

  return Json.mkObj [
    ("where_sql", Json.str whereSql),
    ("params", Json.arr (params.map valToJson).toArray),
    ("join_kinds", Json.arr joinKindStrs.toArray),
    ("django_sql_agree", Json.bool (matchedDjango.length == matchedSql.length)),
    ("rows", Json.arr projected.toArray),
    ("count", Json.num matchedDjango.length)
  ]

private partial def parseScalarExpr (j : Json) : Except String ScalarExpr := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "col" =>
    let col ← j.getObjValAs? String "col"
    let cref : ColRef ←
      match j.getObjVal? "join_idx" with
      | .ok .null => pure (.base col)
      | .ok idxJ => pure (.joined (← idxJ.getNat?) col)
      | .error _ => pure (.base col)
    return .col cref
  | "lit" =>
    let v ← jsonToVal (← j.getObjVal? "value")
    return .lit v
  | "bin_op" =>
    let opStr ← j.getObjValAs? String "op"
    let op ← match opStr with
      | "+" => pure ArithOp.add
      | "-" => pure ArithOp.sub
      | "*" => pure ArithOp.mul
      | other => throw s!"unknown arith op: {other}"
    let l ← parseScalarExpr (← j.getObjVal? "left")
    let r ← parseScalarExpr (← j.getObjVal? "right")
    return .binOp op l r
  | "coalesce" =>
    let arr ← (← j.getObjVal? "args").getArr?
    let args ← arr.toList.mapM parseScalarExpr
    return .coalesce args
  | other => throw s!"unknown scalar expr kind: {other}"

private partial def parseExprFilter (j : Json) : Except String ExprFilterNode := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "always_true" => return .alwaysTrue
  | "always_false" => return .alwaysFalse
  | "cmp" =>
    let opStr ← j.getObjValAs? String "op"
    let op ← match opStr with
      | "exact" => pure CmpOp.eq
      | "gt" => pure CmpOp.gt
      | "gte" => pure CmpOp.gte
      | "lt" => pure CmpOp.lt
      | "lte" => pure CmpOp.lte
      | other => throw s!"unknown cmp op: {other}"
    let l ← parseScalarExpr (← j.getObjVal? "left")
    let r ← parseScalarExpr (← j.getObjVal? "right")
    return .cmp op l r
  | "isnull" =>
    let e ← parseScalarExpr (← j.getObjVal? "expr")
    let flag ← j.getObjValAs? Bool "flag"
    return .isNull e flag
  | "and" =>
    let l ← parseExprFilter (← j.getObjVal? "left")
    let r ← parseExprFilter (← j.getObjVal? "right")
    return .and l r
  | "or" =>
    let l ← parseExprFilter (← j.getObjVal? "left")
    let r ← parseExprFilter (← j.getObjVal? "right")
    return .or l r
  | "not" =>
    let inner ← parseExprFilter (← j.getObjVal? "inner")
    return .not inner
  | other => throw s!"unknown expr filter kind: {other}"

private def parseAggSpec (j : Json) : Except String (String × AggFunc × Option Val) := do
  let alias ← j.getObjValAs? String "alias"
  let funcStr ← j.getObjValAs? String "func"
  let defaultVal : Option Val ←
    match j.getObjVal? "default" with
    | .ok .null => pure none
    | .ok other => pure (some (← jsonToVal other))
    | .error _ => pure none
  let agg ← match funcStr with
    | "count_star" => pure AggFunc.countStar
    | "count" =>
      let e ← parseScalarExpr (← j.getObjVal? "expr")
      let distinct := match j.getObjValAs? Bool "distinct" with | .ok b => b | .error _ => false
      pure (.countCol e distinct)
    | "sum" => pure (.sum (← parseScalarExpr (← j.getObjVal? "expr")))
    | "min" => pure (.min (← parseScalarExpr (← j.getObjVal? "expr")))
    | "max" => pure (.max (← parseScalarExpr (← j.getObjVal? "expr")))
    | other => throw s!"unknown agg func: {other}"
  return (alias, agg, defaultVal)

private def evalExprAndAgg (j : Json) : Except String Json := do
  let table ← j.getObjValAs? String "table"
  let colsJson ← (← j.getObjVal? "columns").getArr?
  let columns ← colsJson.toList.mapM parseColumn
  let baseSchema : TableSchema := { table, columns }
  let js : JoinedSchema := { baseSchema, joins := [] }
  let filterNode ← parseExprFilter (← j.getObjVal? "filter")
  let aggsJson ← (← j.getObjVal? "aggregates").getArr?
  let aggSpecs ← aggsJson.toList.mapM parseAggSpec
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rows ← rowsJson.toList.mapM parseRow

  let envs : List JoinedEnv := rows.map (fun entries => (lookupRow entries, fun _ => none))
  let compiled := compileExprFilter js false filterNode
  let (whereSql, params) := materializeSql (renderExprSqlTokens js compiled)

  let matchedDjango := envs.filter (fun env => evalExprFilterDjango filterNode env)
  let matchedSql := envs.filter (fun env => (evalExprSql compiled env).isTrue)
  let aggPairs := aggSpecs.map (fun (alias, agg, defVal) =>
    (alias, valToJson (evalAggWithDefault agg defVal matchedDjango)))
  let ids := matchedDjango.map (fun env => valToJson (env.1 "id"))

  return Json.mkObj [
    ("where_sql", Json.str whereSql),
    ("params", Json.arr (params.map valToJson).toArray),
    ("django_sql_agree", Json.bool (matchedDjango.length == matchedSql.length)),
    ("matched_ids", Json.arr ids.toArray),
    ("aggregates", Json.mkObj aggPairs)
  ]

private def parseMultiHopEdge (j : Json) : Except String MultiHopEdge := do
  let parentIdx : Option Nat ←
    match j.getObjVal? "parent_idx" with
    | .ok .null => pure none
    | .ok idxJ => pure (some (← idxJ.getNat?))
    | .error _ => pure none
  let fkCol ← j.getObjValAs? String "fk_col"
  let targetTable ← j.getObjValAs? String "target_table"
  let targetAlias ← j.getObjValAs? String "target_alias"
  let targetPkCol ← j.getObjValAs? String "target_pk_col"
  let fkNullable ← j.getObjValAs? Bool "fk_nullable"
  let isMultiValued := match j.getObjValAs? Bool "is_multi_valued" with | .ok b => b | .error _ => false
  let targetColsJson ← (← j.getObjVal? "target_columns").getArr?
  let targetCols ← targetColsJson.toList.mapM parseColumn
  return {
    parentIdx, fkCol, targetTable, targetAlias, targetPkCol, fkNullable, isMultiValued,
    targetSchema := { table := targetTable, columns := targetCols }
  }

private def evalMultiHopEnv
    (edges : List MultiHopEdge) (kinds : List JoinKind)
    (targetTables : List (List Row)) (baseRow : Row) : Option JoinedEnv :=
  let step (acc : List (Option Row)) (idx : Nat) : Option (List (Option Row)) :=
    match edges[idx]?, kinds[idx]? with
    | some edge, some kind =>
      let parentRowOpt : Option Row :=
        match edge.parentIdx with
        | none => some baseRow
        | some p => (acc[p]?).join
      let matchedOpt : Option Row :=
        match parentRowOpt with
        | none => none
        | some prow =>
          let tRows := targetTables[idx]?.getD []
          lookupTargetRow tRows edge.targetPkCol (prow edge.fkCol)
      match matchedOpt, kind with
      | none, .inner => none
      | optRow, _ => some (acc ++ [optRow])
    | _, _ => some acc
  match (List.range edges.length).foldlM step [] with
  | none => none
  | some resolvedRows =>
    some (baseRow, fun idx => (resolvedRows[idx]?).join)

private def evalMultiHopSelect (j : Json) : Except String Json := do
  let dialect ← parseDialect (← j.getObjValAs? String "dialect")
  let table ← j.getObjValAs? String "table"
  let colsJson ← (← j.getObjVal? "columns").getArr?
  let columns ← colsJson.toList.mapM parseColumn
  let baseSchema : TableSchema := { table, columns }
  let edgesJson ← (← j.getObjVal? "edges").getArr?
  let edges ← edgesJson.toList.mapM parseMultiHopEdge
  let filterNode ← parseJoinFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
  let selectRefsJson ← (← j.getObjVal? "select_refs").getArr?
  let selectRefs ← selectRefsJson.toList.mapM (fun item => do
    let col ← item.getObjValAs? String "col"
    match item.getObjVal? "join_idx" with
    | .ok .null => pure (.base col)
    | .ok idxJ => pure (.joined (← idxJ.getNat?) col)
    | .error _ => pure (.base col))
  let baseRowsJson ← (← j.getObjVal? "rows").getArr?
  let baseRows ← baseRowsJson.toList.mapM parseRow
  let targetRowsJson ← (← j.getObjVal? "target_rows").getArr?
  let targetTables ← targetRowsJson.toList.mapM (fun tblJ => do
    let arr ← tblJ.getArr?
    let parsed ← arr.toList.mapM parseRow
    pure (parsed.map lookupRow))

  let js := buildMultiHopSchema baseSchema edges filterNode
  let kinds := (List.range edges.length).map (fun i => resolveEdgeKind edges filterNode i)
  let compiled := compileJoinFilter js false filterNode
  let (whereSql, params) := materializeSql (renderJoinExprTokens dialect js compiled)

  let envs := baseRows.filterMap (fun entries =>
    evalMultiHopEnv edges kinds targetTables (lookupRow entries))
  let matchedDjango := envs.filter (fun env => evalJoinFilterDjango filterNode env)
  let matchedSql := envs.filter (fun env => (evalJoinSqlExpr compiled env).isTrue)
  let projected := matchedDjango.map (fun env =>
    Json.arr (selectRefs.map (fun cref => valToJson (evalColRef env cref))).toArray)
  let joinKindStrs := kinds.map (fun k =>
    Json.str (match k with | .inner => "INNER" | .leftOuter => "LEFT OUTER"))

  return Json.mkObj [
    ("where_sql", Json.str whereSql),
    ("params", Json.arr (params.map valToJson).toArray),
    ("join_kinds", Json.arr joinKindStrs.toArray),
    ("django_sql_agree", Json.bool (matchedDjango.length == matchedSql.length)),
    ("rows", Json.arr projected.toArray),
    ("count", Json.num matchedDjango.length)
  ]

private def evalPrefetchRevFk (j : Json) : Except String Json := do
  let parentPkCol ← j.getObjValAs? String "parent_pk_col"
  let childFkCol ← j.getObjValAs? String "child_fk_col"
  let childPkCol ← j.getObjValAs? String "child_pk_col"
  let parentsJson ← (← j.getObjVal? "parents").getArr?
  let parentEntries ← parentsJson.toList.mapM parseRow
  let childrenJson ← (← j.getObjVal? "children").getArr?
  let childEntries ← childrenJson.toList.mapM parseRow

  let parentRows := parentEntries.map lookupRow
  let childRows := childEntries.map lookupRow
  let batched := prefetchReverseFkBatch parentPkCol childFkCol parentRows childRows
  let nPlusOne := prefetchReverseFkNPlusOne parentPkCol childFkCol parentRows childRows
  let counts := evalReverseFkGroupCount parentPkCol childFkCol childPkCol parentRows childRows

  let batchIds := batched.map (fun (p, cs) =>
    Json.mkObj [
      ("parent_id", valToJson (p parentPkCol)),
      ("child_ids", Json.arr (cs.map (fun c => valToJson (c childPkCol))).toArray)
    ])
  let countObjs := counts.map (fun (p, cnt) =>
    Json.mkObj [
      ("parent_id", valToJson (p parentPkCol)),
      ("count", Json.num cnt)
    ])
  let agree := batched.length == nPlusOne.length &&
    (batched.zip nPlusOne).all (fun ((_, bcs), (_, ncs)) =>
      bcs.map (fun c => c childPkCol) == ncs.map (fun c => c childPkCol))

  return Json.mkObj [
    ("batch_nplus1_agree", Json.bool agree),
    ("groups", Json.arr batchIds.toArray),
    ("counts", Json.arr countObjs.toArray)
  ]

private partial def parseAdvExpr (j : Json) : Except String AdvScalarExpr := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "col" =>
    let col ← j.getObjValAs? String "col"
    return .col (.base col)
  | "lit" =>
    let v ← jsonToVal (← j.getObjVal? "value")
    return .lit v
  | "bin_op" =>
    let opStr ← j.getObjValAs? String "op"
    let op ← match opStr with
      | "+" => pure ArithOp.add
      | "-" => pure ArithOp.sub
      | "*" => pure ArithOp.mul
      | other => throw s!"unknown arith op: {other}"
    return .binOp op (← parseAdvExpr (← j.getObjVal? "left")) (← parseAdvExpr (← j.getObjVal? "right"))
  | "coalesce" =>
    let arr ← (← j.getObjVal? "args").getArr?
    return .coalesce (← arr.toList.mapM parseAdvExpr)
  | "lower" => return .lower (← parseAdvExpr (← j.getObjVal? "arg"))
  | "upper" => return .upper (← parseAdvExpr (← j.getObjVal? "arg"))
  | "length" => return .length (← parseAdvExpr (← j.getObjVal? "arg"))
  | "nullif" =>
    return .nullIf (← parseAdvExpr (← j.getObjVal? "a")) (← parseAdvExpr (← j.getObjVal? "b"))
  | "concat" =>
    let arr ← (← j.getObjVal? "args").getArr?
    return .concat (← arr.toList.mapM parseAdvExpr)
  | "case" =>
    let branchesJson ← (← j.getObjVal? "branches").getArr?
    let branches ← branchesJson.toList.mapM (fun b => do
      let cond ← parseExprFilter (← b.getObjVal? "when")
      let thenExpr ← parseAdvExpr (← b.getObjVal? "then")
      pure (cond, thenExpr))
    let defExpr ← parseAdvExpr (← j.getObjVal? "default")
    return .caseWhen branches defExpr
  | other => throw s!"unknown adv expr kind: {other}"

private def evalAdvExprAndSubquery (j : Json) : Except String Json := do
  let outerRowsJson ← (← j.getObjVal? "outer_rows").getArr?
  let outerEntries ← outerRowsJson.toList.mapM parseRow
  let outerRows := outerEntries.map lookupRow

  let innerRowsJson ← (← j.getObjVal? "inner_rows").getArr?
  let innerEntries ← innerRowsJson.toList.mapM parseRow
  let innerRows := innerEntries.map lookupRow

  let outerKeyCol ← j.getObjValAs? String "outer_key_col"
  let innerFkCol ← j.getObjValAs? String "inner_fk_col"
  let innerFilter ← parseExprFilter (← j.getObjVal? "inner_filter")
  let innerProjectCol ← j.getObjValAs? String "inner_project_col"
  let advExpr ← parseAdvExpr (← j.getObjVal? "adv_expr")

  let pred : Row → Row → Bool := fun outer inner =>
    let ov := outer outerKeyCol
    let iv := inner innerFkCol
    !ov.isNull && ov == iv && evalExprFilterDjango innerFilter (inner, fun _ => none)

  let results := outerRows.map (fun outer =>
    let env : JoinedEnv := (outer, fun _ => none)
    let exprVal := evalAdvExpr advExpr env
    let hasMatch := evalExistsSubquery innerRows pred outer
    let topVal := evalScalarSubquery innerRows pred innerProjectCol outer
    Json.mkObj [
      ("id", valToJson (outer "id")),
      ("expr_val", valToJson exprVal),
      ("has_match", Json.bool hasMatch),
      ("subq_val", valToJson topVal)
    ])

  let existsIds := (outerRows.filter (fun o => evalExistsSubquery innerRows pred o)).map
    (fun o => valToJson (o "id"))
  let notExistsIds := (outerRows.filter (fun o => !(evalExistsSubquery innerRows pred o))).map
    (fun o => valToJson (o "id"))

  return Json.mkObj [
    ("rows", Json.arr results.toArray),
    ("exists_ids", Json.arr existsIds.toArray),
    ("not_exists_ids", Json.arr notExistsIds.toArray)
  ]

private def evalRichTypes (j : Json) : Except String Json := do
  let allCols ← ((← j.getObjVal? "all_cols").getArr?).bind (·.toList.mapM (·.getStr?))
  let pkCol ← j.getObjValAs? String "pk_col"
  let modeKind ← j.getObjValAs? String "defer_mode"
  let modeFields ← ((← j.getObjVal? "defer_fields").getArr?).bind (·.toList.mapM (·.getStr?))
  let mode : DeferMode :=
    if modeKind == "only" then .onlySet modeFields else .deferSet modeFields

  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rowEntries ← rowsJson.toList.mapM parseRow
  let rows := rowEntries.map lookupRow

  let selectedCols := projectColumns allCols pkCol mode
  let hydratedRows := rows.map (fun r =>
    Json.mkObj (allCols.map (fun c =>
      match hydrateDeferredRow allCols pkCol mode r c with
      | .loaded v => (c, valToJson v)
      | .deferred => (c, Json.str "__DEFERRED__"))))

  let bulkKeyCol ← j.getObjValAs? String "in_bulk_key_col"
  let idList : Option (List Val) ←
    match j.getObjVal? "in_bulk_ids" with
    | .ok .null => pure none
    | .ok arr => pure (some (← (← arr.getArr?).toList.mapM jsonToVal))
    | .error _ => pure none
  let bulkPairs := evalInBulk rows bulkKeyCol idList
  let bulkEntries := bulkPairs.map (fun (k, r) =>
    Json.mkObj [("key", valToJson k), ("pk", valToJson (r pkCol))])

  let distinctCols ← ((← j.getObjVal? "distinct_on_cols").getArr?).bind (·.toList.mapM (·.getStr?))
  let distinctRows := evalDistinctOn distinctCols rows
  let distinctPks := distinctRows.map (fun r => valToJson (r pkCol))

  let inAtomic ← j.getObjValAs? Bool "in_atomic"
  let vendorLocks ← j.getObjValAs? Bool "vendor_supports_for_update"
  let nowait ← j.getObjValAs? Bool "nowait"
  let skipLocked ← j.getObjValAs? Bool "skip_locked"
  let lockVal := validateForUpdate
    { inAtomicBlock := inAtomic, vendorSupportsForUpdate := vendorLocks }
    { nowait := nowait, skipLocked := skipLocked, noKey := false, ofTables := [] }
  let lockStatus := match lockVal with
    | .ok => "ok"
    | .errInvalidOptions => "err_invalid_options"
    | .errOutsideTransaction => "err_outside_transaction"

  let aliasNames ← ((← j.getObjVal? "alias_names").getArr?).bind (·.toList.mapM (·.getStr?))
  let annNames ← ((← j.getObjVal? "annotate_names").getArr?).bind (·.toList.mapM (·.getStr?))
  let exprSpecs :=
    (annNames.map (fun n => { name := n, selected := true : NamedExprSpec })) ++
    (aliasNames.map (fun n => { name := n, selected := false : NamedExprSpec }))
  let outCols := outputColumnNames selectedCols exprSpecs

  return Json.mkObj [
    ("selected_cols", Json.arr (selectedCols.map Json.str).toArray),
    ("output_cols", Json.arr (outCols.map Json.str).toArray),
    ("hydrated_rows", Json.arr hydratedRows.toArray),
    ("in_bulk", Json.arr bulkEntries.toArray),
    ("distinct_on_pks", Json.arr distinctPks.toArray),
    ("for_update_status", Json.str lockStatus)
  ]

private def projectRows (selectCols : List String) (rows : List Row) : Json :=
  Json.arr (rows.map (fun r =>
    Json.arr (selectCols.map (fun col => valToJson (r col))).toArray)).toArray

private def projectRow (selectCols : List String) (r : Row) : Json :=
  Json.arr (selectCols.map (fun col => valToJson (r col))).toArray

private def parseKvList (j : Json) : Except String (List (String × Val)) := do
  let obj ← j.getObj?
  let mut out : List (String × Val) := []
  for (k, v) in obj.toList do
    out := out ++ [(k, ← jsonToVal v)]
  return out

private def evalUpserts (j : Json) : Except String Json := do
  let mode ← j.getObjValAs? String "mode"
  if mode == "model_save" then
    let req : ModelSaveRequest := {
      forceInsert := ← j.getObjValAs? Bool "force_insert"
      forceUpdate := ← j.getObjValAs? Bool "force_update"
      updateFieldsNonEmpty := ← j.getObjValAs? Bool "update_fields_non_empty"
      pkSet := ← j.getObjValAs? Bool "pk_set"
      stateAdding := ← j.getObjValAs? Bool "state_adding"
      pkHasDefault := ← j.getObjValAs? Bool "pk_has_default"
      rowExistsInDb := ← j.getObjValAs? Bool "row_exists_in_db"
    }
    let outcomeStr :=
      match planModelSave req with
      | .errorInvalidForce => "error_invalid_force"
      | .errorNoPkForUpdate => "error_no_pk_for_update"
      | .errorNotUpdated => "error_not_updated"
      | .updated => "updated"
      | .inserted => "inserted"
    return Json.mkObj [("outcome", Json.str outcomeStr)]

  let selectCols ← ((← j.getObjVal? "select_cols").getArr?).bind (·.toList.mapM (·.getStr?))
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rowEntries ← rowsJson.toList.mapM parseRow
  let rows := rowEntries.map lookupRow

  if mode == "bulk_update" then
    let pkCol ← j.getObjValAs? String "pk_col"
    let itemsJson ← (← j.getObjVal? "items").getArr?
    let mut items : List BulkUpdateItem := []
    for it in itemsJson.toList do
      let pkVal ← jsonToVal (← it.getObjVal? "pk")
      let assigns ← parseKvList (← it.getObjVal? "assignments")
      items := items ++ [(pkVal, assigns)]
    let (caseRows, affected) := applyBulkUpdateCase pkCol items rows
    let seqRows := applyBulkUpdateSeq pkCol items rows
    let projCase := projectRows selectCols caseRows
    let projSeq := projectRows selectCols seqRows
    return Json.mkObj [
      ("rows", projCase),
      ("affected", Json.num affected),
      ("batched_seq_agree", Json.bool (projCase == projSeq))
    ]

  if mode == "insert_ignore" then
    let conflictCols ← ((← j.getObjVal? "conflict_cols").getArr?).bind (·.toList.mapM (·.getStr?))
    let incJson ← (← j.getObjVal? "incoming").getArr?
    let incEntries ← incJson.toList.mapM parseRow
    let incoming := incEntries.map lookupRow
    let outRows := applyInsertIgnore conflictCols incoming rows
    return Json.mkObj [
      ("rows", projectRows selectCols outRows)
    ]

  if mode == "upsert" then
    let conflictCols ← ((← j.getObjVal? "conflict_cols").getArr?).bind (·.toList.mapM (·.getStr?))
    let updateCols ← ((← j.getObjVal? "update_cols").getArr?).bind (·.toList.mapM (·.getStr?))
    let incJson ← (← j.getObjVal? "incoming").getArr?
    let incEntries ← incJson.toList.mapM parseRow
    let incoming := incEntries.map lookupRow
    let outRows := applyUpsert conflictCols updateCols incoming rows
    return Json.mkObj [
      ("rows", projectRows selectCols outRows)
    ]

  if mode == "get_or_create" then
    let matchKvs ← parseKvList (← j.getObjVal? "match")
    let newEntries ← parseRow (← j.getObjVal? "new_row")
    let newRow := lookupRow newEntries
    let matchPred : Row → Bool := fun r => matchKvs.all (fun (c, v) => r c == v)
    let (outRows, resRow, created) := applyGetOrCreate matchPred newRow rows
    let (_, _, secondCreated) := applyGetOrCreate matchPred newRow outRows
    return Json.mkObj [
      ("rows", projectRows selectCols outRows),
      ("row", projectRow selectCols resRow),
      ("created", Json.bool created),
      ("second_created", Json.bool secondCreated)
    ]

  if mode == "update_or_create" then
    let matchKvs ← parseKvList (← j.getObjVal? "match")
    let updateDefaults ← parseKvList (← j.getObjVal? "update_defaults")
    let createEntries ← parseRow (← j.getObjVal? "create_row")
    let createRow := lookupRow createEntries
    let matchPred : Row → Bool := fun r => matchKvs.all (fun (c, v) => r c == v)
    let (outRows, resRow, created) := applyUpdateOrCreate matchPred updateDefaults createRow rows
    return Json.mkObj [
      ("rows", projectRows selectCols outRows),
      ("row", projectRow selectCols resRow),
      ("created", Json.bool created)
    ]

  throw s!"unknown upserts mode: {mode}"

private def evalWinCascade (j : Json) : Except String Json := do
  let dialect ← parseDialect (← j.getObjValAs? String "dialect")
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rowEntries ← rowsJson.toList.mapM parseRow

  -- Group rows by partition key (string/int/null) while preserving distinct partition values,
  -- and sort each partition by (order_col ASC, id ASC) to match deterministic SQL window evaluation.
  let partCol ← j.getObjValAs? String "part_col"
  let orderCol ← j.getObjValAs? String "order_col"
  let valCol ← j.getObjValAs? String "val_col"
  let lagOffset ← j.getObjValAs? Nat "lag_offset"
  let lagDefault ← jsonToVal (← j.getObjVal? "lag_default")

  let frameStart : Option Int ←
    match j.getObjVal? "frame_start" with
    | .ok .null => pure none
    | .ok v =>
      match ← jsonToVal v with
      | .int n => pure (some n)
      | _ => throw "frame_start must be int or null"
    | .error _ => pure none
  let frameEnd : Option Int ←
    match j.getObjVal? "frame_end" with
    | .ok .null => pure none
    | .ok v =>
      match ← jsonToVal v with
      | .int n => pure (some n)
      | _ => throw "frame_end must be int or null"
    | .error _ => pure none

  let cmpRow (a b : List (String × Val)) : Bool :=
    let pA := lookupRow a partCol
    let pB := lookupRow b partCol
    match compareVals dialect false pA pB with
    | .lt => true
    | .gt => false
    | .eq =>
      let oA := lookupRow a orderCol
      let oB := lookupRow b orderCol
      match compareVals dialect false oA oB with
      | .lt => true
      | .gt => false
      | .eq => compareVals dialect false (lookupRow a "id") (lookupRow b "id") == .lt

  let sorted := (rowEntries.toArray.qsort cmpRow).toList

  -- Partition consecutive rows with equal partition key.
  let splitParts : List (List (List (String × Val))) :=
    sorted.foldl (fun acc r =>
      match acc.reverse with
      | [] => [[r]]
      | lastPart :: revInit =>
        match lastPart with
        | [] => (revInit.reverse) ++ [[r]]
        | firstRow :: _ =>
          if lookupRow firstRow partCol == lookupRow r partCol then
            revInit.reverse ++ [lastPart ++ [r]]
          else
            acc ++ [[r]]
    ) []

  let mut winRows : List Json := []
  for part in splitParts do
    let orderInts : List Int := part.map (fun r =>
      match lookupRow r orderCol with
      | .int n => n
      | _ => 0)
    let vals : List Val := part.map (fun r => lookupRow r valCol)
    let rns := evalRowNumber part
    let rks := evalRank orderInts
    let drks := evalDenseRank orderInts
    let lags := evalLag vals lagOffset lagDefault
    let leads := evalLead vals lagOffset lagDefault

    for idx in List.range part.length do
      let r := part[idx]!
      let frameVals := sliceRowFrame vals idx frameStart frameEnd
      let fv := evalFirstValue frameVals
      let lv := evalLastValue frameVals
      let nonNullInts : List Int := frameVals.filterMap (fun v =>
        match v with | .int n => some n | _ => none)
      let fSum : Val :=
        if nonNullInts.isEmpty then .null
        else .int (nonNullInts.foldl (· + ·) 0)
      let fCnt : Val := .int (Int.ofNat nonNullInts.length)

      -- Extended DB functions on row columns
      let vA := lookupRow r "a"
      let vB := lookupRow r "b"
      let sVal := lookupRow r "txt"
      let gVal := evalGreatestPair dialect vA vB
      let lVal := evalLeastPair dialect vA vB
      let absVal := evalAbs vA
      let trimVal := evalTrim sVal
      let leftVal := evalLeft sVal 3
      let rightVal := evalRight sVal 2
      let substrVal := evalSubstr sVal 2 (some 3)
      let replVal := evalReplace sVal (.str "a") (.str "X")

      winRows := winRows ++ [Json.mkObj [
        ("id", valToJson (lookupRow r "id")),
        ("row_number", Json.num (rns[idx]!)),
        ("rank", Json.num (rks[idx]!)),
        ("dense_rank", Json.num (drks[idx]!)),
        ("lag", valToJson (lags[idx]?.getD .null)),
        ("lead", valToJson (leads[idx]?.getD .null)),
        ("first_value", valToJson fv),
        ("last_value", valToJson lv),
        ("frame_sum", valToJson fSum),
        ("frame_count", valToJson fCnt),
        ("greatest", valToJson gVal),
        ("least", valToJson lVal),
        ("abs_a", valToJson absVal),
        ("trim_txt", valToJson trimVal),
        ("left_txt", valToJson leftVal),
        ("right_txt", valToJson rightVal),
        ("substr_txt", valToJson substrVal),
        ("replace_txt", valToJson replVal)
      ]]

  -- Cascade deletion oracle section
  let parentsArr ← (← j.getObjVal? "cascade_parents").getArr?
  let parents ← parentsArr.toList.mapM (·.getNat?)
  let delRootsArr ← (← j.getObjVal? "cascade_delete_roots").getArr?
  let delRoots ← delRootsArr.toList.mapM (·.getNat?)
  let parseOptChild (cJ : Json) : Except String (RowId × Option RowId) := do
    let cid ← cJ.getObjValAs? Nat "id"
    let fk : Option RowId ←
      match cJ.getObjVal? "parent_id" with
      | .ok .null => pure none
      | .ok v => pure (some (← v.getNat?))
      | .error _ => pure none
    return (cid, fk)
  let cascChildren ← ((← j.getObjVal? "cascade_children").getArr?).bind (·.toList.mapM parseOptChild)
  let setNullChildren ← ((← j.getObjVal? "set_null_children").getArr?).bind (·.toList.mapM parseOptChild)
  let protChildren ← ((← j.getObjVal? "protect_children").getArr?).bind (·.toList.mapM parseOptChild)

  let blocked := protectCheck delRoots protChildren
  let cascEdges : List (RowId × RowId) := cascChildren.filterMap (fun (cid, fk) =>
    match fk with
    | some pid => some (cid + 100000, pid)
    | none => none)
  let allNodes : List RowId := parents ++ cascChildren.map (fun p => p.1 + 100000)
  let survivingNodes := applyCascadeDelete allNodes cascEdges delRoots
  let survivingParents := parents.filter (fun p => survivingNodes.contains p)
  let survivingCascChildren := (cascChildren.map Prod.fst).filter (fun c =>
    survivingNodes.contains (c + 100000))
  let updatedSetNull := applySetNullDelete delRoots setNullChildren
  let setNullOut := updatedSetNull.map (fun (cid, fk) =>
    Json.mkObj [
      ("id", Json.num cid),
      ("parent_id", match fk with | some p => Json.num p | none => .null)
    ])

  return Json.mkObj [
    ("window_rows", Json.arr winRows.toArray),
    ("protect_blocked", Json.bool blocked),
    ("surviving_parents", Json.arr (survivingParents.map (fun (n : Nat) => Json.num n)).toArray),
    ("surviving_cascade_children", Json.arr (survivingCascChildren.map (fun (n : Nat) => Json.num n)).toArray),
    ("set_null_children", Json.arr setNullOut.toArray)
  ]

private def parseWireDialect (s : String) : Except String WireDialect :=
  match s with
  | "sqlite" => .ok .sqlite
  | "postgres" | "postgresql" => .ok .postgres
  | other => .error s!"unknown wire dialect: {other}"

private def jsonToWireVal (j : Json) : Except String WireVal := do
  let kind ← j.getObjValAs? String "kind"
  match kind with
  | "null" => return .null
  | "int" =>
    let n ← j.getObjValAs? Int "value"
    return .int n
  | "float_bits" =>
    let bits ← j.getObjValAs? Nat "value"
    return .floatBits (UInt64.ofNat bits)
  | "str" =>
    let s ← j.getObjValAs? String "value"
    return .str s
  | "bool" =>
    let b ← j.getObjValAs? Bool "value"
    return .bool b
  | other => throw s!"unknown wire value kind: {other}"

private def wireValToJson : WireVal → Json
  | .null => Json.mkObj [("kind", Json.str "null")]
  | .int n => Json.mkObj [("kind", Json.str "int"), ("value", Json.num n)]
  | .floatBits bits => Json.mkObj [("kind", Json.str "float_bits"), ("value", Json.num bits.toNat)]
  | .str s => Json.mkObj [("kind", Json.str "str"), ("value", Json.str s)]
  | .bool b => Json.mkObj [("kind", Json.str "bool"), ("value", Json.bool b)]

private def parseWireColSpec (j : Json) : Except String WireColSpec := do
  let attname ← j.getObjValAs? String "attname"
  let isBool ← j.getObjValAs? Bool "is_bool"
  return { attname, isBool }

private def evalWireExec (j : Json) : Except String Json := do
  let dialect ← parseWireDialect (← j.getObjValAs? String "dialect")
  let sql ← j.getObjValAs? String "sql"
  let (rewrittenSql, paramIndices) := rewriteDjangoSqlString dialect sql

  let reqJson ← j.getObjVal? "route_request"
  let routeReq : DirectWireRouteRequest := {
    directDriverEnabled := ← reqJson.getObjValAs? Bool "direct_driver_enabled"
    supportedVendor := ← reqJson.getObjValAs? Bool "supported_vendor"
    notInAtomicBlock := ← reqJson.getObjValAs? Bool "not_in_atomic_block"
    autocommitEnabled := ← reqJson.getObjValAs? Bool "autocommit_enabled"
    notDebugCursor := ← reqJson.getObjValAs? Bool "not_debug_cursor"
    notQueriesLogged := ← reqJson.getObjValAs? Bool "not_queries_logged"
    notMemorySqlite := ← reqJson.getObjValAs? Bool "not_memory_sqlite"
    primitiveColumnsOnly := ← reqJson.getObjValAs? Bool "primitive_columns_only"
    noCustomConverters := ← reqJson.getObjValAs? Bool "no_custom_converters"
    supportedParamsOnly := ← reqJson.getObjValAs? Bool "supported_params_only"
  }
  let routeStr := match routeDirectWire routeReq with
    | .directWire => "direct_wire"
    | .dbapiNative => "dbapi_native"

  let specsJson ← (← j.getObjVal? "specs").getArr?
  let specs ← specsJson.toList.mapM parseWireColSpec
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rows ← rowsJson.toList.mapM (fun rj => do
    let arr ← rj.getArr?
    arr.toList.mapM jsonToWireVal)
  let directHydrated := directWireHydrateRows specs rows
  let dbapiHydrated := dbapiHydrateRows specs rows
  let hydrateAgree := directHydrated == dbapiHydrated
  let hydratedJson := directHydrated.map (fun obj =>
    Json.mkObj (obj.map (fun (k, v) => (k, wireValToJson v))))

  let snapJson ← j.getObjVal? "snapshot"
  let committedIds ← ((← snapJson.getObjVal? "committed_ids").getArr?).bind
    (·.toList.mapM (·.getInt?))
  let writeIds ← ((← snapJson.getObjVal? "write_ids").getArr?).bind
    (·.toList.mapM (·.getInt?))
  let inAtomic ← snapJson.getObjValAs? Bool "in_atomic_block"
  let autocommit ← snapJson.getObjValAs? Bool "autocommit"
  let doCommit ← snapJson.getObjValAs? Bool "commit"
  let mkRow (n : Int) : Row := fun col => if col == "id" then .int n else .null
  let initSt : DbVisibilityState := {
    committed := committedIds.map mkRow
    djangoTxBuf := none
    inAtomicBlock := inAtomic
    autocommit := autocommit
  }
  let afterWrite := applyDjangoWrite initSt (writeIds.map mkRow)
  let finalSt := if doCommit then commitDjangoTx afterWrite else afterWrite
  let djangoIds := (observeDjango finalSt).map (fun r => r "id")
  let wireIds := (observeDirectWire finalSt).map (fun r => r "id")

  return Json.mkObj [
    ("rewritten_sql", Json.str rewrittenSql),
    ("placeholder_count", Json.num paramIndices.length),
    ("param_indices", Json.arr (paramIndices.map (fun (n : Nat) => Lean.toJson n)).toArray),
    ("route_decision", Json.str routeStr),
    ("hydrate_agree", Json.bool hydrateAgree),
    ("hydrated_rows", Json.arr hydratedJson.toArray),
    ("snapshot_agree", Json.bool (djangoIds == wireIds)),
    ("django_ids", Json.arr (djangoIds.map valToJson).toArray),
    ("direct_wire_ids", Json.arr (wireIds.map valToJson).toArray)
  ]

private def parseUnifiedTxOp (j : Json) : Except String UnifiedTxOp := do
  let kind ← j.getObjValAs? String "op"
  let mkRow (n : Int) : Row := fun col => if col == "id" then .int n else .null
  match kind with
  | "begin" => return .beginTx
  | "write" =>
    let ids ← ((← j.getObjVal? "ids").getArr?).bind (·.toList.mapM (·.getInt?))
    return .write (ids.map mkRow)
  | "savepoint" =>
    let sid ← j.getObjValAs? String "sid"
    return .savepoint sid
  | "rollback_to_savepoint" =>
    let sid ← j.getObjValAs? String "sid"
    return .rollbackToSavepoint sid
  | "release_savepoint" =>
    let sid ← j.getObjValAs? String "sid"
    return .releaseSavepoint sid
  | "commit" => return .commit
  | "rollback" => return .rollback
  | other => throw s!"unknown unified tx op: {other}"

private def evalWireV2 (j : Json) : Except String Json := do
  let reqJson ← j.getObjVal? "route_request"
  let routeReq : UnifiedWireRouteRequest := {
    directDriverEnabled := ← reqJson.getObjValAs? Bool "direct_driver_enabled"
    supportedVendor := ← reqJson.getObjValAs? Bool "supported_vendor"
    isUnifiedRustBackend := ← reqJson.getObjValAs? Bool "is_unified_rust_backend"
    notInAtomicBlock := ← reqJson.getObjValAs? Bool "not_in_atomic_block"
    autocommitEnabled := ← reqJson.getObjValAs? Bool "autocommit_enabled"
    notMemorySqlite := ← reqJson.getObjValAs? Bool "not_memory_sqlite"
    notDebugCursor := ← reqJson.getObjValAs? Bool "not_debug_cursor"
    notQueriesLogged := ← reqJson.getObjValAs? Bool "not_queries_logged"
    noExecuteWrappers := ← reqJson.getObjValAs? Bool "no_execute_wrappers"
    primitiveColumnsOnly := ← reqJson.getObjValAs? Bool "primitive_columns_only"
    noCustomConverters := ← reqJson.getObjValAs? Bool "no_custom_converters"
    supportedParamsOnly := ← reqJson.getObjValAs? Bool "supported_params_only"
  }
  let routeStr := match routeUnifiedWire routeReq with
    | .directWire => "direct_wire"
    | .dbapiNative => "dbapi_native"

  let asyncReqJson ← j.getObjVal? "async_route_request"
  let asyncRouteReq : AsyncPgWireRouteRequest := {
    directDriverEnabled := ← asyncReqJson.getObjValAs? Bool "direct_driver_enabled"
    isPostgres := ← asyncReqJson.getObjValAs? Bool "is_postgres"
    notInAtomicBlock := ← asyncReqJson.getObjValAs? Bool "not_in_atomic_block"
    autocommitEnabled := ← asyncReqJson.getObjValAs? Bool "autocommit_enabled"
    notDebugCursor := ← asyncReqJson.getObjValAs? Bool "not_debug_cursor"
    notQueriesLogged := ← asyncReqJson.getObjValAs? Bool "not_queries_logged"
    noExecuteWrappers := ← asyncReqJson.getObjValAs? Bool "no_execute_wrappers"
    primitiveColumnsOnly := ← asyncReqJson.getObjValAs? Bool "primitive_columns_only"
    noCustomConverters := ← asyncReqJson.getObjValAs? Bool "no_custom_converters"
    supportedParamsOnly := ← asyncReqJson.getObjValAs? Bool "supported_params_only"
  }
  let asyncRouteStr := match routeAsyncPgWire asyncRouteReq with
    | .directWire => "direct_wire"
    | .dbapiNative => "dbapi_native"

  let mkRow (n : Int) : Row := fun col => if col == "id" then .int n else .null
  let txJson ← j.getObjVal? "tx_trace"
  let initIds ← ((← txJson.getObjVal? "initial_ids").getArr?).bind (·.toList.mapM (·.getInt?))
  let opsJson ← (← txJson.getObjVal? "ops").getArr?
  let ops ← opsJson.toList.mapM parseUnifiedTxOp
  let initSt : UnifiedSessionState := {
    committed := initIds.map mkRow
    active := initIds.map mkRow
    inTransaction := false
    savepoints := []
  }
  let finalSt := runUnifiedTxOps initSt ops
  let committedOut := finalSt.committed.map (fun r => valToJson (r "id"))
  let djangoOut := (observeUnifiedDjango finalSt).map (fun r => valToJson (r "id"))
  let wireOut := (observeUnifiedWire finalSt).map (fun r => valToJson (r "id"))
  let spNames := finalSt.savepoints.map (fun p => Json.str p.1)

  let specsJson ← (← j.getObjVal? "specs").getArr?
  let specs ← specsJson.toList.mapM parseWireColSpec
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rows ← rowsJson.toList.mapM (fun rj => do
    let arr ← rj.getArr?
    arr.toList.mapM jsonToWireVal)
  let asyncHyd := asyncWireHydrateRows specs rows
  let syncHyd := directWireHydrateRows specs rows
  let dbapiHyd := dbapiHydrateRows specs rows

  let snapIds ← ((← j.getObjVal? "concurrent_snapshot_ids").getArr?).bind
    (·.toList.mapM (·.getInt?))
  let snapRows := snapIds.map mkRow
  let qEven : ReadOnlyQuery := fun rs =>
    rs.filterMap (fun r =>
      match r "id" with
      | .int n => if n % 2 == 0 then some (.int n) else none
      | _ => none)
  let qGt : ReadOnlyQuery := fun rs =>
    rs.filterMap (fun r =>
      match r "id" with
      | .int n => if n > 2 then some (.int n) else none
      | _ => none)
  let fwd := execPairForward snapRows qEven qGt
  let rev := execPairReversed snapRows qEven qGt
  let pairAgree := fwd.1 == rev.1

  return Json.mkObj [
    ("route_decision", Json.str routeStr),
    ("async_route_decision", Json.str asyncRouteStr),
    ("committed_ids", Json.arr committedOut.toArray),
    ("django_ids", Json.arr djangoOut.toArray),
    ("wire_ids", Json.arr wireOut.toArray),
    ("visibility_agree", Json.bool (djangoOut == wireOut)),
    ("in_transaction", Json.bool finalSt.inTransaction),
    ("savepoints", Json.arr spNames.toArray),
    ("async_sync_agree", Json.bool (asyncHyd == syncHyd && asyncHyd == dbapiHyd)),
    ("concurrent_order_independent", Json.bool pairAgree),
    ("concurrent_even_count", Json.num fwd.1.1.length),
    ("concurrent_gt_count", Json.num fwd.1.2.length)
  ]

private def parseTuple (j : Json) : Except String RowTuple := do
  let arr ← j.getArr?
  arr.toList.mapM jsonToVal

private def tupleToJson (t : RowTuple) : Json :=
  Json.arr (t.map valToJson).toArray

private def evalRelComb (j : Json) : Except String Json := do
  let subop ← j.getObjValAs? String "subop"
  match subop with
  | "anti_join" =>
    let parentPkCol ← j.getObjValAs? String "parent_pk_col"
    let childFkCol ← j.getObjValAs? String "child_fk_col"
    let childFilter ← parseFilter (← j.getObjVal? "child_filter") (negatedInMatchesNull j)
    let parentsJson ← (← j.getObjVal? "parents").getArr?
    let parentEntries ← parentsJson.toList.mapM parseRow
    let childrenJson ← (← j.getObjVal? "children").getArr?
    let childEntries ← childrenJson.toList.mapM parseRow
    let parentRows := parentEntries.map lookupRow
    let childRows := childEntries.map lookupRow
    let pred : Row → Bool := fun c => evalFilterDjango childFilter c
    let keptDjango := parentRows.filter (fun p =>
      evalDjangoReverseFkExclude parentPkCol childFkCol childRows pred p)
    let keptSql := parentRows.filter (fun p =>
      (evalAntiJoinSql parentPkCol childFkCol childRows pred p).isTrue)
    let djangoIds := keptDjango.map (fun p => valToJson (p parentPkCol))
    let sqlIds := keptSql.map (fun p => valToJson (p parentPkCol))
    return Json.mkObj [
      ("django_sql_agree", Json.bool (djangoIds == sqlIds)),
      ("kept_ids", Json.arr djangoIds.toArray)
    ]
  | "m2m_join" =>
    let basePkCol ← j.getObjValAs? String "base_pk_col"
    let throughFromCol ← j.getObjValAs? String "through_from_col"
    let throughToCol ← j.getObjValAs? String "through_to_col"
    let targetPkCol ← j.getObjValAs? String "target_pk_col"
    let targetFilter ← parseFilter (← j.getObjVal? "target_filter") (negatedInMatchesNull j)
    let baseRows := (← (← (← j.getObjVal? "base_rows").getArr?).toList.mapM parseRow).map lookupRow
    let throughRows := (← (← (← j.getObjVal? "through_rows").getArr?).toList.mapM parseRow).map lookupRow
    let targetRows := (← (← (← j.getObjVal? "target_rows").getArr?).toList.mapM parseRow).map lookupRow
    let matchingBaseIds := (baseRows.filter (fun b =>
      let joined := evalM2mTwoHopJoin basePkCol throughFromCol throughToCol targetPkCol throughRows targetRows b
      joined.any (fun tgt => evalFilterDjango targetFilter tgt))).map (fun b => valToJson (b basePkCol))
    let counts := baseRows.map (fun b =>
      let joined := evalM2mTwoHopJoin basePkCol throughFromCol throughToCol targetPkCol throughRows targetRows b
      Json.mkObj [
        ("id", valToJson (b basePkCol)),
        ("count", Json.num joined.length)
      ])
    return Json.mkObj [
      ("matched_base_ids", Json.arr matchingBaseIds.toArray),
      ("counts", Json.arr counts.toArray)
    ]
  | "combinator" =>
    let kindStr ← j.getObjValAs? String "combinator"
    let kind ← match kindStr with
      | "union" => pure CombinatorKind.union
      | "union_all" => pure CombinatorKind.unionAll
      | "intersection" => pure CombinatorKind.intersection
      | "difference" => pure CombinatorKind.difference
      | other => throw s!"unknown combinator: {other}"
    let lhs ← (← (← j.getObjVal? "lhs").getArr?).toList.mapM parseTuple
    let rhs ← (← (← j.getObjVal? "rhs").getArr?).toList.mapM parseTuple
    let out := evalCombinator kind lhs rhs
    return Json.mkObj [
      ("rows", Json.arr (out.map tupleToJson).toArray),
      ("count", Json.num out.length)
    ]
  | "proxy" =>
    let table ← j.getObjValAs? String "table"
    let proxyName ← j.getObjValAs? String "proxy_name"
    let colsJson ← (← j.getObjVal? "columns").getArr?
    let columns ← colsJson.toList.mapM parseColumn
    let filterNode ← parseFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
    let rows := (← (← (← j.getObjVal? "rows").getArr?).toList.mapM parseRow).map lookupRow
    let spec : ProxyModelSpec := {
      concreteSchema := { table, columns },
      proxyName := proxyName,
      isProxy := true
    }
    let concreteRes := evalConcreteQuery filterNode rows
    let proxyRes := evalProxyQuery spec filterNode rows
    let concreteIds := concreteRes.map (fun r => valToJson (r "id"))
    let proxyIds := proxyRes.map (fun h => valToJson (h.data "id"))
    let allTagged := proxyRes.all (fun h => h.modelTag == proxyName)
    return Json.mkObj [
      ("equiv", Json.bool (concreteIds == proxyIds && allTagged)),
      ("ids", Json.arr proxyIds.toArray)
    ]
  | other => throw s!"unknown rel_comb subop: {other}"

private partial def parseJsonVal : Json → Except String JsonVal
  | .null => .ok .jNull
  | .bool b => .ok (.jBool b)
  | .str s => .ok (.jStr s)
  | .num n =>
    if n.exponent == 0 then .ok (.jInt n.mantissa)
    else .error s!"non-integer JSON num not supported: {n}"
  | .arr xs => do
    let parsed ← xs.toList.mapM parseJsonVal
    return .jArr parsed
  | .obj kvs => do
    let mut entries : List (String × JsonVal) := []
    for (k, v) in kvs.toList do
      entries := entries ++ [(k, ← parseJsonVal v)]
    return .jObj entries

private def parseJsonStep (j : Json) : Except String JsonStep := do
  match j with
  | .str s => return .key s
  | .num n =>
    if n.exponent == 0 && n.mantissa ≥ 0 then
      return .idx n.mantissa.toNat
    else
      throw s!"invalid json index step: {j}"
  | _ => throw s!"invalid json step: {j}"

private def parseOptDateTimeVal (j : Json) : Except String (Option DateTimeVal) := do
  match j with
  | .null => return none
  | _ =>
    let year ← j.getObjValAs? Int "year"
    let month ← j.getObjValAs? Nat "month"
    let day ← j.getObjValAs? Nat "day"
    let hour ← j.getObjValAs? Nat "hour"
    let minute ← j.getObjValAs? Nat "minute"
    let second ← j.getObjValAs? Nat "second"
    return some { year, month, day, hour, minute, second }

private def evalCoverageExt (j : Json) : Except String Json := do
  let subop ← j.getObjValAs? String "subop"
  match subop with
  | "datetime" =>
    let rowsArr ← (← j.getObjVal? "rows").getArr?
    let mut outRows : List Json := []
    for r in rowsArr.toList do
      let dtOpt ← parseOptDateTimeVal r
      let yJson : Json := match extractYear dtOpt with | none => .null | some y => Json.num y
      let mJson : Json := match extractMonth dtOpt with | none => .null | some m => Json.num m
      let dJson : Json := match extractDay dtOpt with | none => .null | some d => Json.num d
      let hJson : Json := match extractHour dtOpt with | none => .null | some h => Json.num h
      let miJson : Json := match extractMinute dtOpt with | none => .null | some mi => Json.num mi
      let sJson : Json := match extractSecond dtOpt with | none => .null | some s => Json.num s
      let tdJson : Json := match truncDate dtOpt with
        | none => .null
        | some d => Json.mkObj [("year", Json.num d.year), ("month", Json.num d.month), ("day", Json.num d.day)]
      outRows := outRows ++ [Json.mkObj [
        ("year", yJson),
        ("month", mJson),
        ("day", dJson),
        ("hour", hJson),
        ("minute", miJson),
        ("second", sJson),
        ("trunc_date", tdJson)
      ]]
    return Json.mkObj [("rows", Json.arr outRows.toArray)]
  | "json_path" =>
    let pathArr ← (← j.getObjVal? "path").getArr?
    let steps ← pathArr.toList.mapM parseJsonStep
    let p1Arr ← (← j.getObjVal? "path_prefix").getArr?
    let p1 ← p1Arr.toList.mapM parseJsonStep
    let p2Arr ← (← j.getObjVal? "path_suffix").getArr?
    let p2 ← p2Arr.toList.mapM parseJsonStep
    let hasKeyName ← j.getObjValAs? String "has_key"
    let targetVal ← parseJsonVal (← j.getObjVal? "target")
    let docsArr ← (← j.getObjVal? "docs").getArr?
    let mut exactIds : List Json := []
    let mut isNullIds : List Json := []
    let mut hasKeyIds : List Json := []
    let mut assocOk : Bool := true
    for item in docsArr.toList do
      let idVal ← item.getObjValAs? Int "id"
      let docRaw ← item.getObjVal? "doc"
      let colOpt : Option JsonVal ← match docRaw with
        | .null => pure none
        | other => pure (some (← parseJsonVal other))
      if evalJsonPathExact steps targetVal colOpt then
        exactIds := exactIds ++ [Json.num idVal]
      if evalJsonPathIsNull steps colOpt then
        isNullIds := isNullIds ++ [Json.num idVal]
      match colOpt with
      | some v =>
        if evalJsonHasKey hasKeyName v then
          hasKeyIds := hasKeyIds ++ [Json.num idVal]
        let lhs := evalJsonPath (p1 ++ p2) v
        let rhs := (evalJsonPath p1 v).bind (evalJsonPath p2)
        let same := match lhs, rhs with
          | none, none => true
          | some a, some b => jsonValEq a b
          | _, _ => false
        if !same then
          assocOk := false
      | none => pure ()
    return Json.mkObj [
      ("exact_ids", Json.arr exactIds.toArray),
      ("isnull_ids", Json.arr isNullIds.toArray),
      ("has_key_ids", Json.arr hasKeyIds.toArray),
      ("assoc_ok", Json.bool assocOk)
    ]
  | "mti_join" =>
    let parentsArr ← (← j.getObjVal? "parents").getArr?
    let childrenArr ← (← j.getObjVal? "children").getArr?
    let mut parents : List MtiParentRow := []
    for p in parentsArr.toList do
      let pk ← p.getObjValAs? Nat "pk"
      let vals ← parseRow (← p.getObjVal? "vals")
      parents := parents ++ [{ pk, parentVals := vals }]
    let mut children : List MtiChildRow := []
    for c in childrenArr.toList do
      let ptr ← c.getObjValAs? Nat "parent_ptr"
      let vals ← parseRow (← c.getObjVal? "vals")
      children := children ++ [{ parentPtr := ptr, childVals := vals }]
    let joined := mtiInnerJoin parents children
    let filterNode ← parseFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
    let selectCols ← ((← j.getObjVal? "select_cols").getArr?).bind (·.toList.mapM (·.getStr?))
    let merged := joined.map mtiMergedRow
    let kept := merged.filter (fun entries => evalFilterDjango filterNode (lookupRow entries))
    let projected := kept.map (fun entries =>
      Json.arr (selectCols.map (fun col => valToJson (lookupRow entries col))).toArray)
    return Json.mkObj [
      ("joined_count", Json.num joined.length),
      ("child_count", Json.num children.length),
      ("rows", Json.arr projected.toArray),
      ("count", Json.num kept.length)
    ]
  | "chunk_stream" =>
    let k ← j.getObjValAs? Nat "chunk_size"
    let itemsArr ← (← j.getObjVal? "items").getArr?
    let items ← itemsArr.toList.mapM jsonToVal
    let chunks := iterChunkList k items
    let flat := chunks.flatten
    return Json.mkObj [
      ("chunk_count", Json.num chunks.length),
      ("chunk_sizes", Json.arr (chunks.map (fun c => Json.num c.length)).toArray),
      ("flattened", Json.arr (flat.map valToJson).toArray),
      ("equiv", Json.bool (flat == items))
    ]
  | "expr_wrapper_q" =>
    let table ← j.getObjValAs? String "table"
    let colsJson ← (← j.getObjVal? "columns").getArr?
    let columns ← colsJson.toList.mapM parseColumn
    let schema : TableSchema := { table, columns }
    let filterNode ← parseFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
    let rowsJson ← (← j.getObjVal? "rows").getArr?
    let rows ← rowsJson.toList.mapM parseRow
    let mut flags : List Json := []
    let mut strictFlags : List Json := []
    let mut negFlags : List Json := []
    for entries in rows do
      let row := lookupRow entries
      let rawOpt := evalBoolWrapper schema filterNode row
      let strictOpt := evalBoolWrapperStrict schema filterNode row
      let negOpt := evalBoolWrapper schema (.not filterNode) row
      flags := flags ++ [match rawOpt with | none => .null | some b => .bool b]
      strictFlags := strictFlags ++ [match strictOpt with | none => .null | some b => .bool b]
      negFlags := negFlags ++ [match negOpt with | none => .null | some b => .bool b]
    return Json.mkObj [
      ("flags", Json.arr flags.toArray),
      ("strict_flags", Json.arr strictFlags.toArray),
      ("neg_flags", Json.arr negFlags.toArray)
    ]
  | "route" =>
    let req : CoverageExtRouteRequest := {
      supportedVendor := ← j.getObjValAs? Bool "supported_vendor",
      validSchemaOrLinearMti := ← j.getObjValAs? Bool "valid_schema_or_linear_mti",
      readOnlyIfMti := ← j.getObjValAs? Bool "read_only_if_mti",
      dateTimeTzSafe := ← j.getObjValAs? Bool "datetime_tz_safe",
      supportedLookupOrExpr := ← j.getObjValAs? Bool "supported_lookup_or_expr",
      positiveChunkSizeIfIterator := ← j.getObjValAs? Bool "positive_chunk_size_if_iterator",
      prefetchHasChunkSizeIfIterator := ← j.getObjValAs? Bool "prefetch_has_chunk_size_if_iterator",
      standardModelHydration := ← j.getObjValAs? Bool "standard_model_hydration"
    }
    let isNative := routeCoverageExt req == .native
    return Json.mkObj [("native", Json.bool isNative)]
  | other => throw s!"unknown coverage_ext subop: {other}"

private def evalRequest (j : Json) : Except String Json := do
  let op : String :=
    match j.getObjValAs? String "op" with
    | .ok s => s
    | .error _ => "select"
  if op == "coverage_ext" then
    return ← evalCoverageExt j
  if op == "join_select" then
    return ← evalJoinSelect j
  if op == "expr_agg" then
    return ← evalExprAndAgg j
  if op == "multihop_select" then
    return ← evalMultiHopSelect j
  if op == "prefetch_rev_fk" then
    return ← evalPrefetchRevFk j
  if op == "adv_expr_subq" then
    return ← evalAdvExprAndSubquery j
  if op == "rich_types" then
    return ← evalRichTypes j
  if op == "upserts" then
    return ← evalUpserts j
  if op == "rel_comb" then
    return ← evalRelComb j
  if op == "win_cascade" then
    return ← evalWinCascade j
  if op == "wire_exec" then
    return ← evalWireExec j
  if op == "wire_v2" then
    return ← evalWireV2 j
  let dialect ← parseDialect (← j.getObjValAs? String "dialect")
  let table ← j.getObjValAs? String "table"
  let colsJson ← (← j.getObjVal? "columns").getArr?
  let columns ← colsJson.toList.mapM parseColumn
  let schema : TableSchema := { table, columns }
  let selectCols ← ((← j.getObjVal? "select_cols").getArr?).bind (·.toList.mapM (·.getStr?))
  let filterNode ← parseFilter (← j.getObjVal? "filter") (negatedInMatchesNull j)
  let rowsJson ← (← j.getObjVal? "rows").getArr?
  let rows ← rowsJson.toList.mapM parseRow

  if op == "update" then
    let assignObj ← (← j.getObjVal? "assignments").getObj?
    let mut assignments : List (String × Val) := []
    for (k, v) in assignObj.toList do
      assignments := assignments ++ [(k, ← jsonToVal v)]
    let compiledExpr := compileFilter schema false filterNode
    let (sql, params) := materializeSql (renderUpdateTokens schema dialect assignments filterNode)
    let updatedDjango := rows.map (fun entries =>
      if evalFilterDjango filterNode (lookupRow entries)
      then applyRowEntriesUpdate assignments entries
      else entries)
    let updatedSql := rows.map (fun entries =>
      if (evalSqlExpr compiledExpr (lookupRow entries)).isTrue
      then applyRowEntriesUpdate assignments entries
      else entries)
    let affected := (rows.filter (fun entries => evalFilterDjango filterNode (lookupRow entries))).length
    let projected := updatedDjango.map (fun entries =>
      Json.arr (selectCols.map (fun col => valToJson (lookupRow entries col))).toArray)
    return Json.mkObj [
      ("sql", Json.str sql),
      ("params", Json.arr (params.map valToJson).toArray),
      ("django_sql_agree", Json.bool (updatedDjango == updatedSql)),
      ("affected", Json.num affected),
      ("rows", Json.arr projected.toArray)
    ]

  if op == "delete" then
    let compiledExpr := compileFilter schema false filterNode
    let (sql, params) := materializeSql (renderDeleteTokens schema dialect filterNode)
    let survivingDjango := rows.filter (fun entries =>
      !(evalFilterDjango filterNode (lookupRow entries)))
    let survivingSql := rows.filter (fun entries =>
      !((evalSqlExpr compiledExpr (lookupRow entries)).isTrue))
    let deleted := (rows.filter (fun entries => evalFilterDjango filterNode (lookupRow entries))).length
    let projected := survivingDjango.map (fun entries =>
      Json.arr (selectCols.map (fun col => valToJson (lookupRow entries col))).toArray)
    return Json.mkObj [
      ("sql", Json.str sql),
      ("params", Json.arr (params.map valToJson).toArray),
      ("django_sql_agree", Json.bool (survivingDjango == survivingSql)),
      ("deleted", Json.num deleted),
      ("rows", Json.arr projected.toArray)
    ]

  let orderTerms ← ((← j.getObjVal? "order_by").getArr?).bind (·.toList.mapM parseOrderTerm)
  let sliceStart ← j.getObjValAs? Nat "slice_start"
  let sliceStop : Option Nat ←
    match j.getObjVal? "slice_stop" with
    | .ok .null => pure none
    | .ok other => pure (some (← other.getNat?))
    | .error _ => pure none
  let slice : SliceSpec := { start := sliceStart, stop := sliceStop }

  let compiledExpr := compileFilter schema false filterNode
  let tokens := renderExprTokens dialect table compiledExpr
  let (whereSql, params) := materializeSql tokens

  let filtered := rows.filter (fun entries =>
    evalFilterDjango filterNode (lookupRow entries))
  let sqlFiltered := rows.filter (fun entries =>
    (evalSqlExpr compiledExpr (lookupRow entries)).isTrue)

  let sorted := sortRows dialect orderTerms filtered
  let sliced := applySlice slice sorted
  let projected := sliced.map (fun entries =>
    Json.arr (selectCols.map (fun col => valToJson (lookupRow entries col))).toArray)

  return Json.mkObj [
    ("where_sql", Json.str whereSql),
    ("params", Json.arr (params.map valToJson).toArray),
    ("django_sql_agree", Json.bool (filtered == sqlFiltered)),
    ("rows", Json.arr projected.toArray),
    ("count", Json.num filtered.length),
    ("exists", Json.bool (!filtered.isEmpty))
  ]

end Oracle

def main : IO Unit := do
  let stdin ← IO.getStdin
  let input ← stdin.readToEnd
  match Json.parse input >>= Oracle.evalRequest with
  | .ok out => IO.println out.compress
  | .error err =>
    IO.eprintln s!"oracle error: {err}"
    IO.Process.exit 1
