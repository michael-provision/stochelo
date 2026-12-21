import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

inductive ColRef where
  | base (col : String)
  | joined (joinIdx : Nat) (col : String)
  deriving DecidableEq, Repr

inductive JoinKind where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

structure JoinSpec where
  fkCol : String
  targetTable : String
  targetAlias : String
  targetPkCol : String
  fkNullable : Bool
  targetSchema : TableSchema
  deriving DecidableEq, Repr

structure JoinedSchema where
  baseSchema : TableSchema
  joins : List (JoinSpec × JoinKind)
  deriving DecidableEq, Repr

namespace JoinedSchema

def colRefNullable (js : JoinedSchema) : ColRef → Bool
  | .base col => js.baseSchema.isNullable col
  | .joined idx col =>
    match js.joins[idx]? with
    | some (_, .leftOuter) => true
    | some (spec, .inner) => spec.targetSchema.isNullable col
    | none => true

def colRefQualifier (js : JoinedSchema) : ColRef → String × String
  | .base col => (js.baseSchema.table, col)
  | .joined idx col =>
    match js.joins[idx]? with
    | some (spec, _) => (spec.targetAlias, col)
    | none => (js.baseSchema.table, col)

end JoinedSchema

abbrev JoinedEnv := Row × (Nat → Option Row)

def evalColRef (env : JoinedEnv) : ColRef → Val
  | .base col => env.1 col
  | .joined idx col =>
    match env.2 idx with
    | some targetRow => targetRow col
    | none => .null

def JoinedEnvWellTyped (js : JoinedSchema) (env : JoinedEnv) : Prop :=
  RowWellTyped js.baseSchema env.1 ∧
  ∀ idx spec kind,
    js.joins[idx]? = some (spec, kind) →
    (match env.2 idx with
      | some targetRow => RowWellTyped spec.targetSchema targetRow
      | none => kind = .leftOuter)

inductive JoinFilterNode where
  | atom (col : ColRef) (lookup : Lookup)
  | and (left right : JoinFilterNode)
  | or (left right : JoinFilterNode)
  | not (inner : JoinFilterNode)
  | alwaysTrue
  | alwaysFalse
  deriving DecidableEq, Repr

def JoinFilterWellFormed : JoinFilterNode → Prop
  | .atom _ lk => LookupWellFormed lk
  | .and l r => JoinFilterWellFormed l ∧ JoinFilterWellFormed r
  | .or l r => JoinFilterWellFormed l ∧ JoinFilterWellFormed r
  | .not inner => JoinFilterWellFormed inner
  | .alwaysTrue => True
  | .alwaysFalse => True

def evalJoinFilterDjango : JoinFilterNode → JoinedEnv → Bool
  | .atom cref lk, env => (evalLookupTri (evalColRef env cref) lk).isTrue
  | .and l r, env => evalJoinFilterDjango l env && evalJoinFilterDjango r env
  | .or l r, env => evalJoinFilterDjango l env || evalJoinFilterDjango r env
  | .not inner, env => !(evalJoinFilterDjango inner env)
  | .alwaysTrue, _ => true
  | .alwaysFalse, _ => false

def lookupRejectsNull : Lookup → Bool
  | .exact .null => false
  | .exact _ => true
  | .iexact _ => true
  | .gt _ => true
  | .gte _ => true
  | .lt _ => true
  | .lte _ => true
  | .inList vals => !(vals.filter (fun v => !v.isNull)).isEmpty
  | .isNull false => true
  | .isNull true => false
  | .range _ _ => true
  | .contains _ => true
  | .icontains _ => true
  | .startswith _ => true
  | .istartswith _ => true
  | .endswith _ => true
  | .iendswith _ => true

def joinStrictInFilter (targetIdx : Nat) : JoinFilterNode → Bool
  | .atom (.joined idx _) lk => idx == targetIdx && lookupRejectsNull lk
  | .and l r => joinStrictInFilter targetIdx l || joinStrictInFilter targetIdx r
  | _ => false

def chooseJoinKind (fkNullable : Bool) (targetIdx : Nat) (filter : JoinFilterNode) : JoinKind :=
  if !fkNullable || joinStrictInFilter targetIdx filter then .inner else .leftOuter

inductive JoinSqlExpr where
  | eq (col : ColRef) (v : Val)
  | iexact (col : ColRef) (s : String)
  | gt (col : ColRef) (v : Val)
  | gte (col : ColRef) (v : Val)
  | lt (col : ColRef) (v : Val)
  | lte (col : ColRef) (v : Val)
  | inParams (col : ColRef) (vals : List Val)
  | between (col : ColRef) (lo hi : Val)
  | strContains (col : ColRef) (s : String) (caseSensitive : Bool)
  | strStartsWith (col : ColRef) (s : String) (caseSensitive : Bool)
  | strEndsWith (col : ColRef) (s : String) (caseSensitive : Bool)
  | isNull (col : ColRef)
  | isNotNull (col : ColRef)
  | and (l r : JoinSqlExpr)
  | or (l r : JoinSqlExpr)
  | not (inner : JoinSqlExpr)
  | constTrue
  | constFalse
  deriving DecidableEq, Repr

def evalJoinSqlExpr : JoinSqlExpr → JoinedEnv → TriBool
  | .eq c v, env => Val.sqlEq (evalColRef env c) v
  | .iexact c s, env => Val.sqlIExact (evalColRef env c) (.str s)
  | .gt c v, env => Val.sqlGt (evalColRef env c) v
  | .gte c v, env => Val.sqlGte (evalColRef env c) v
  | .lt c v, env => Val.sqlLt (evalColRef env c) v
  | .lte c v, env => Val.sqlLte (evalColRef env c) v
  | .inParams c vals, env => Val.sqlInList (evalColRef env c) vals
  | .between c lo hi, env => Val.sqlBetween (evalColRef env c) lo hi
  | .strContains c s cs, env => Val.sqlStrContains cs (evalColRef env c) (.str s)
  | .strStartsWith c s cs, env => Val.sqlStrStartsWith cs (evalColRef env c) (.str s)
  | .strEndsWith c s cs, env => Val.sqlStrEndsWith cs (evalColRef env c) (.str s)
  | .isNull c, env => TriBool.ofBool (evalColRef env c).isNull
  | .isNotNull c, env => TriBool.ofBool (!(evalColRef env c).isNull)
  | .and l r, env => TriBool.and (evalJoinSqlExpr l env) (evalJoinSqlExpr r env)
  | .or l r, env => TriBool.or (evalJoinSqlExpr l env) (evalJoinSqlExpr r env)
  | .not inner, env => TriBool.not (evalJoinSqlExpr inner env)
  | .constTrue, _ => .t
  | .constFalse, _ => .f

def compileJoinLookupRaw (c : ColRef) : Lookup → JoinSqlExpr
  | .exact .null => .isNull c
  | .exact v => .eq c v
  | .iexact s => .iexact c s
  | .gt v => .gt c v
  | .gte v => .gte c v
  | .lt v => .lt c v
  | .lte v => .lte c v
  | .inList vals =>
    let nonNulls := vals.filter (fun v => !v.isNull)
    if nonNulls.isEmpty then .constFalse else .inParams c nonNulls
  | .isNull true => .isNull c
  | .isNull false => .isNotNull c
  | .range lo hi => .between c lo hi
  | .contains s => .strContains c s true
  | .icontains s => .strContains c s false
  | .startswith s => .strStartsWith c s true
  | .istartswith s => .strStartsWith c s false
  | .endswith s => .strEndsWith c s true
  | .iendswith s => .strEndsWith c s false

def compileJoinFilter (js : JoinedSchema) (underNegation : Bool) : JoinFilterNode → JoinSqlExpr
  | .atom c lk =>
    let base := compileJoinLookupRaw c lk
    if underNegation && js.colRefNullable c && lookupCanReturnUnknown lk then
      .and base (.isNotNull c)
    else
      base
  | .and l r => .and (compileJoinFilter js underNegation l) (compileJoinFilter js underNegation r)
  | .or l r => .or (compileJoinFilter js underNegation l) (compileJoinFilter js underNegation r)
  | .not inner => .not (compileJoinFilter js true inner)
  | .alwaysTrue => .constTrue
  | .alwaysFalse => .constFalse

def renderJoinCol (js : JoinedSchema) (c : ColRef) : String :=
  let (tbl, col) := js.colRefQualifier c
  qualifiedCol tbl col

def renderJoinExprTokens (dialect : Dialect) (js : JoinedSchema) : JoinSqlExpr → List SqlToken
  | .eq c v => [.raw s!"{renderJoinCol js c} = ", .param v]
  | .iexact c s =>
    match dialect with
    | .sqlite =>
      [.raw s!"{renderJoinCol js c} LIKE ", .param (.str (escapeLike s)), .raw " ESCAPE '\\'"]
    | .postgres =>
      [.raw s!"UPPER({renderJoinCol js c}::text) = UPPER(", .param (.str s), .raw ")"]
  | .gt c v => [.raw s!"{renderJoinCol js c} > ", .param v]
  | .gte c v => [.raw s!"{renderJoinCol js c} >= ", .param v]
  | .lt c v => [.raw s!"{renderJoinCol js c} < ", .param v]
  | .lte c v => [.raw s!"{renderJoinCol js c} <= ", .param v]
  | .inParams c vals =>
    let rec joinParams : List Val → List SqlToken
      | [] => []
      | [v] => [.param v]
      | v :: rest => .param v :: .raw ", " :: joinParams rest
    [.raw s!"{renderJoinCol js c} IN ("] ++ joinParams vals ++ [.raw ")"]
  | .between c lo hi =>
    [.raw s!"{renderJoinCol js c} BETWEEN ", .param lo, .raw " AND ", .param hi]
  | .strContains c s cs =>
    let pat := s!"%{escapeLike s}%"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{renderJoinCol js c} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{renderJoinCol js c}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({renderJoinCol js c}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .strStartsWith c s cs =>
    let pat := s!"{escapeLike s}%"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{renderJoinCol js c} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{renderJoinCol js c}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({renderJoinCol js c}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .strEndsWith c s cs =>
    let pat := s!"%{escapeLike s}"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{renderJoinCol js c} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{renderJoinCol js c}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({renderJoinCol js c}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .isNull c => [.raw s!"{renderJoinCol js c} IS NULL"]
  | .isNotNull c => [.raw s!"{renderJoinCol js c} IS NOT NULL"]
  | .and l r =>
    [.raw "("] ++ renderJoinExprTokens dialect js l ++ [.raw " AND "] ++
      renderJoinExprTokens dialect js r ++ [.raw ")"]
  | .or l r =>
    [.raw "("] ++ renderJoinExprTokens dialect js l ++ [.raw " OR "] ++
      renderJoinExprTokens dialect js r ++ [.raw ")"]
  | .not inner =>
    [.raw "NOT ("] ++ renderJoinExprTokens dialect js inner ++ [.raw ")"]
  | .constTrue => [.raw "1 = 1"]
  | .constFalse => [.raw "1 = 0"]

structure SingleHopJoinRequest where
  supportedVendor : Bool
  concreteNonProxyModels : Bool
  singleHopForwardFkOnly : Bool
  standardLookupsOnly : Bool
  noAnnotationsOrExpressions : Bool
  standardModelHydration : Bool
  noExtraOrRaw : Bool
  noDistinctOnFields : Bool
  noDirectQueryAccess : Bool
  deriving DecidableEq, Repr

def SupportedSingleHopJoin (req : SingleHopJoinRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModels = true ∧
  req.singleHopForwardFkOnly = true ∧
  req.standardLookupsOnly = true ∧
  req.noAnnotationsOrExpressions = true ∧
  req.standardModelHydration = true ∧
  req.noExtraOrRaw = true ∧
  req.noDistinctOnFields = true ∧
  req.noDirectQueryAccess = true

def routeSingleHopJoin (req : SingleHopJoinRequest) : RouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModels then .fallbackDjango .modelInheritanceOrProxy
  else if !req.singleHopForwardFkOnly then .fallbackDjango .hasJoinsOrRelations
  else if !req.standardLookupsOnly then .fallbackDjango .hasUnsupportedLookup
  else if !req.noAnnotationsOrExpressions then .fallbackDjango .hasAnnotationsOrExpressions
  else if !req.standardModelHydration then .fallbackDjango .hasCustomInitOrSignals
  else if !req.noExtraOrRaw then .fallbackDjango .hasExtraOrRaw
  else if !req.noDistinctOnFields then .fallbackDjango .distinctOnFields
  else if !req.noDirectQueryAccess then .fallbackDjango .directQueryAccess
  else .native

end Stochelo
