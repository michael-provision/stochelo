import Manouche.Semantics

namespace Manouche

inductive Dialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive SqlExpr where
  | eq (col : String) (v : Val)
  | iexact (col : String) (s : String)
  | gt (col : String) (v : Val)
  | gte (col : String) (v : Val)
  | lt (col : String) (v : Val)
  | lte (col : String) (v : Val)
  | inParams (col : String) (vals : List Val)
  | between (col : String) (lo hi : Val)
  | strContains (col : String) (s : String) (caseSensitive : Bool)
  | strStartsWith (col : String) (s : String) (caseSensitive : Bool)
  | strEndsWith (col : String) (s : String) (caseSensitive : Bool)
  | isNull (col : String)
  | isNotNull (col : String)
  | and (l r : SqlExpr)
  | or (l r : SqlExpr)
  | not (inner : SqlExpr)
  | constTrue
  | constFalse
  deriving DecidableEq, Repr

def evalSqlExpr : SqlExpr → Row → TriBool
  | .eq col v, row => Val.sqlEq (row col) v
  | .iexact col s, row => Val.sqlIExact (row col) (.str s)
  | .gt col v, row => Val.sqlGt (row col) v
  | .gte col v, row => Val.sqlGte (row col) v
  | .lt col v, row => Val.sqlLt (row col) v
  | .lte col v, row => Val.sqlLte (row col) v
  | .inParams col vals, row => Val.sqlInList (row col) vals
  | .between col lo hi, row => Val.sqlBetween (row col) lo hi
  | .strContains col s cs, row => Val.sqlStrContains cs (row col) (.str s)
  | .strStartsWith col s cs, row => Val.sqlStrStartsWith cs (row col) (.str s)
  | .strEndsWith col s cs, row => Val.sqlStrEndsWith cs (row col) (.str s)
  | .isNull col, row => TriBool.ofBool (row col).isNull
  | .isNotNull col, row => TriBool.ofBool (!(row col).isNull)
  | .and l r, row => TriBool.and (evalSqlExpr l row) (evalSqlExpr r row)
  | .or l r, row => TriBool.or (evalSqlExpr l row) (evalSqlExpr r row)
  | .not inner, row => TriBool.not (evalSqlExpr inner row)
  | .constTrue, _ => .t
  | .constFalse, _ => .f

def compileLookupRaw (col : String) : Lookup → SqlExpr
  | .exact .null => .isNull col
  | .exact v => .eq col v
  | .iexact s => .iexact col s
  | .gt v => .gt col v
  | .gte v => .gte col v
  | .lt v => .lt col v
  | .lte v => .lte col v
  | .inList vals =>
    let nonNulls := vals.filter (fun v => !v.isNull)
    if nonNulls.isEmpty then .constFalse else .inParams col nonNulls
  | .isNull true => .isNull col
  | .isNull false => .isNotNull col
  | .range lo hi => .between col lo hi
  | .contains s => .strContains col s true
  | .icontains s => .strContains col s false
  | .startswith s => .strStartsWith col s true
  | .istartswith s => .strStartsWith col s false
  | .endswith s => .strEndsWith col s true
  | .iendswith s => .strEndsWith col s false

def lookupCanReturnUnknown : Lookup → Bool
  | .exact .null => false
  | .isNull _ => false
  | .inList vals => !(vals.filter (fun v => !v.isNull)).isEmpty
  | _ => true

def compileFilter (schema : TableSchema) (underNegation : Bool) : FilterNode → SqlExpr
  | .atom col lk =>
    let base := compileLookupRaw col lk
    if underNegation && schema.isNullable col && lookupCanReturnUnknown lk then
      .and base (.isNotNull col)
    else
      base
  | .and l r => .and (compileFilter schema underNegation l) (compileFilter schema underNegation r)
  | .or l r => .or (compileFilter schema underNegation l) (compileFilter schema underNegation r)
  | .not inner => .not (compileFilter schema true inner)
  | .alwaysTrue => .constTrue
  | .alwaysFalse => .constFalse

inductive SqlToken where
  | raw (text : String)
  | param (value : Val)
  deriving DecidableEq, Repr

def quoteIdent (ident : String) : String :=
  let escaped := ident.replace "\"" "\"\""
  s!"\"{escaped}\""

def qualifiedCol (table col : String) : String :=
  s!"{quoteIdent table}.{quoteIdent col}"

def escapeLike (s : String) : String :=
  s.replace "\\" "\\\\" |>.replace "%" "\\%" |>.replace "_" "\\_"

def renderExprTokens (dialect : Dialect) (table : String) : SqlExpr → List SqlToken
  | .eq col v =>
    [.raw s!"{qualifiedCol table col} = ", .param v]
  | .iexact col s =>
    match dialect with
    | .sqlite =>
      [.raw s!"{qualifiedCol table col} LIKE ", .param (.str (escapeLike s)), .raw " ESCAPE '\\'"]
    | .postgres =>
      [.raw s!"UPPER({qualifiedCol table col}::text) = UPPER(", .param (.str s), .raw ")"]
  | .gt col v =>
    [.raw s!"{qualifiedCol table col} > ", .param v]
  | .gte col v =>
    [.raw s!"{qualifiedCol table col} >= ", .param v]
  | .lt col v =>
    [.raw s!"{qualifiedCol table col} < ", .param v]
  | .lte col v =>
    [.raw s!"{qualifiedCol table col} <= ", .param v]
  | .inParams col vals =>
    let rec joinParams : List Val → List SqlToken
      | [] => []
      | [v] => [.param v]
      | v :: rest => .param v :: .raw ", " :: joinParams rest
    [.raw s!"{qualifiedCol table col} IN ("] ++ joinParams vals ++ [.raw ")"]
  | .between col lo hi =>
    [.raw s!"{qualifiedCol table col} BETWEEN ", .param lo, .raw " AND ", .param hi]
  | .strContains col s cs =>
    let pat := s!"%{escapeLike s}%"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{qualifiedCol table col} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{qualifiedCol table col}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({qualifiedCol table col}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .strStartsWith col s cs =>
    let pat := s!"{escapeLike s}%"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{qualifiedCol table col} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{qualifiedCol table col}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({qualifiedCol table col}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .strEndsWith col s cs =>
    let pat := s!"%{escapeLike s}"
    match dialect, cs with
    | .sqlite, _ =>
      [.raw s!"{qualifiedCol table col} LIKE ", .param (.str pat), .raw " ESCAPE '\\'"]
    | .postgres, true =>
      [.raw s!"{qualifiedCol table col}::text LIKE ", .param (.str pat)]
    | .postgres, false =>
      [.raw s!"UPPER({qualifiedCol table col}::text) LIKE UPPER(", .param (.str pat), .raw ")"]
  | .isNull col =>
    [.raw s!"{qualifiedCol table col} IS NULL"]
  | .isNotNull col =>
    [.raw s!"{qualifiedCol table col} IS NOT NULL"]
  | .and l r =>
    [.raw "("] ++ renderExprTokens dialect table l ++ [.raw " AND "] ++ renderExprTokens dialect table r ++ [.raw ")"]
  | .or l r =>
    [.raw "("] ++ renderExprTokens dialect table l ++ [.raw " OR "] ++ renderExprTokens dialect table r ++ [.raw ")"]
  | .not inner =>
    [.raw "NOT ("] ++ renderExprTokens dialect table inner ++ [.raw ")"]
  | .constTrue =>
    [.raw "1 = 1"]
  | .constFalse =>
    [.raw "1 = 0"]

def countParamTokens : List SqlToken → Nat
  | [] => 0
  | .raw _ :: rest => countParamTokens rest
  | .param _ :: rest => 1 + countParamTokens rest

def extractParams : List SqlToken → List Val
  | [] => []
  | .raw _ :: rest => extractParams rest
  | .param v :: rest => v :: extractParams rest

def materializeSql (tokens : List SqlToken) : String × List Val :=
  let sql := tokens.foldl (fun acc tok =>
    match tok with
    | .raw s => acc ++ s
    | .param _ => acc ++ "%s") ""
  (sql, extractParams tokens)

inductive FallbackReason where
  | unsupportedVendor
  | modelInheritanceOrProxy
  | hasJoinsOrRelations
  | hasAnnotationsOrExpressions
  | hasCustomInitOrSignals
  | hasExtraOrRaw
  | hasUnsupportedLookup
  | directQueryAccess
  | distinctOnFields
  deriving DecidableEq, Repr

structure StranglerRequest where
  supportedVendor : Bool
  concreteNonProxyModel : Bool
  singleTableOnly : Bool
  standardLookupsOnly : Bool
  noAnnotationsOrExpressions : Bool
  standardModelHydration : Bool
  noExtraOrRaw : Bool
  noDistinctOnFields : Bool
  noDirectQueryAccess : Bool
  deriving DecidableEq, Repr

inductive RouteDecision where
  | native
  | fallbackDjango (reason : FallbackReason)
  deriving DecidableEq, Repr

def SupportedRequest (req : StranglerRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModel = true ∧
  req.singleTableOnly = true ∧
  req.standardLookupsOnly = true ∧
  req.noAnnotationsOrExpressions = true ∧
  req.standardModelHydration = true ∧
  req.noExtraOrRaw = true ∧
  req.noDistinctOnFields = true ∧
  req.noDirectQueryAccess = true

def routeQuery (req : StranglerRequest) : RouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModel then .fallbackDjango .modelInheritanceOrProxy
  else if !req.singleTableOnly then .fallbackDjango .hasJoinsOrRelations
  else if !req.standardLookupsOnly then .fallbackDjango .hasUnsupportedLookup
  else if !req.noAnnotationsOrExpressions then .fallbackDjango .hasAnnotationsOrExpressions
  else if !req.standardModelHydration then .fallbackDjango .hasCustomInitOrSignals
  else if !req.noExtraOrRaw then .fallbackDjango .hasExtraOrRaw
  else if !req.noDistinctOnFields then .fallbackDjango .distinctOnFields
  else if !req.noDirectQueryAccess then .fallbackDjango .directQueryAccess
  else .native

end Manouche
