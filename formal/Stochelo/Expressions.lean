import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Joins

namespace Stochelo

inductive ArithOp where
  | add
  | sub
  | mul
  deriving DecidableEq, Repr

inductive ScalarExpr where
  | col (cref : ColRef)
  | lit (v : Val)
  | binOp (op : ArithOp) (left right : ScalarExpr)
  | coalesce (args : List ScalarExpr)

def evalArithOp (op : ArithOp) (a b : Val) : Val :=
  match a, b with
  | .int x, .int y =>
    match op with
    | .add => .int (x + y)
    | .sub => .int (x - y)
    | .mul => .int (x * y)
  | _, _ => .null

def evalScalarExpr : ScalarExpr → JoinedEnv → Val
  | .col cref, env => evalColRef env cref
  | .lit v, _ => v
  | .binOp op l r, env => evalArithOp op (evalScalarExpr l env) (evalScalarExpr r env)
  | .coalesce args, env => evalCoalesce args env
where
  evalCoalesce : List ScalarExpr → JoinedEnv → Val
    | [], _ => .null
    | e :: rest, env =>
      let v := evalScalarExpr e env
      if v.isNull then evalCoalesce rest env else v

def scalarExprCanBeNull (js : JoinedSchema) : ScalarExpr → Bool
  | .col cref => js.colRefNullable cref
  | .lit v => v.isNull
  | .binOp _ l r => scalarExprCanBeNull js l || scalarExprCanBeNull js r
  | .coalesce args => canBeNullList args
where
  canBeNullList : List ScalarExpr → Bool
    | [] => true
    | e :: rest => scalarExprCanBeNull js e && canBeNullList rest

def ScalarExprWellTyped : ScalarExpr → JoinedEnv → Prop
  | .col _, _ => True
  | .lit _, _ => True
  | .binOp _ l r, env =>
    ScalarExprWellTyped l env ∧ ScalarExprWellTyped r env ∧
    (evalScalarExpr l env ≠ .null → ∃ x, evalScalarExpr l env = .int x) ∧
    (evalScalarExpr r env ≠ .null → ∃ y, evalScalarExpr r env = .int y)
  | .coalesce args, env => argsWellTyped args env
where
  argsWellTyped : List ScalarExpr → JoinedEnv → Prop
    | [], _ => True
    | e :: rest, env => ScalarExprWellTyped e env ∧ argsWellTyped rest env

inductive CmpOp where
  | eq
  | gt
  | gte
  | lt
  | lte
  deriving DecidableEq, Repr

def evalCmpOp : CmpOp → Val → Val → TriBool
  | .eq, a, b => Val.sqlEq a b
  | .gt, a, b => Val.sqlGt a b
  | .gte, a, b => Val.sqlGte a b
  | .lt, a, b => Val.sqlLt a b
  | .lte, a, b => Val.sqlLte a b

inductive ExprFilterNode where
  | cmp (op : CmpOp) (lhs rhs : ScalarExpr)
  | isNull (expr : ScalarExpr) (flag : Bool)
  | and (left right : ExprFilterNode)
  | or (left right : ExprFilterNode)
  | not (inner : ExprFilterNode)
  | alwaysTrue
  | alwaysFalse

def evalExprFilterDjango : ExprFilterNode → JoinedEnv → Bool
  | .cmp op l r, env => (evalCmpOp op (evalScalarExpr l env) (evalScalarExpr r env)).isTrue
  | .isNull e true, env => (evalScalarExpr e env).isNull
  | .isNull e false, env => !(evalScalarExpr e env).isNull
  | .and l r, env => evalExprFilterDjango l env && evalExprFilterDjango r env
  | .or l r, env => evalExprFilterDjango l env || evalExprFilterDjango r env
  | .not inner, env => !(evalExprFilterDjango inner env)
  | .alwaysTrue, _ => true
  | .alwaysFalse, _ => false

def ExprFilterWellTyped : ExprFilterNode → JoinedEnv → Prop
  | .cmp _ l r, env => ScalarExprWellTyped l env ∧ ScalarExprWellTyped r env
  | .isNull e _, env => ScalarExprWellTyped e env
  | .and l r, env => ExprFilterWellTyped l env ∧ ExprFilterWellTyped r env
  | .or l r, env => ExprFilterWellTyped l env ∧ ExprFilterWellTyped r env
  | .not inner, env => ExprFilterWellTyped inner env
  | .alwaysTrue, _ => True
  | .alwaysFalse, _ => True

inductive ExprSqlNode where
  | cmp (op : CmpOp) (lhs rhs : ScalarExpr)
  | isNull (expr : ScalarExpr)
  | isNotNull (expr : ScalarExpr)
  | and (left right : ExprSqlNode)
  | or (left right : ExprSqlNode)
  | not (inner : ExprSqlNode)
  | constTrue
  | constFalse

def evalExprSql : ExprSqlNode → JoinedEnv → TriBool
  | .cmp op l r, env => evalCmpOp op (evalScalarExpr l env) (evalScalarExpr r env)
  | .isNull e, env => TriBool.ofBool (evalScalarExpr e env).isNull
  | .isNotNull e, env => TriBool.ofBool (!(evalScalarExpr e env).isNull)
  | .and l r, env => TriBool.and (evalExprSql l env) (evalExprSql r env)
  | .or l r, env => TriBool.or (evalExprSql l env) (evalExprSql r env)
  | .not inner, env => TriBool.not (evalExprSql inner env)
  | .constTrue, _ => .t
  | .constFalse, _ => .f

def compileExprFilter (js : JoinedSchema) (underNegation : Bool) : ExprFilterNode → ExprSqlNode
  | .cmp op l r =>
    let base := ExprSqlNode.cmp op l r
    if underNegation then
      let withL := if scalarExprCanBeNull js l then .and base (.isNotNull l) else base
      if scalarExprCanBeNull js r then .and withL (.isNotNull r) else withL
    else
      base
  | .isNull e true => .isNull e
  | .isNull e false => .isNotNull e
  | .and l r => .and (compileExprFilter js underNegation l) (compileExprFilter js underNegation r)
  | .or l r => .or (compileExprFilter js underNegation l) (compileExprFilter js underNegation r)
  | .not inner => .not (compileExprFilter js true inner)
  | .alwaysTrue => .constTrue
  | .alwaysFalse => .constFalse

def renderArithOp : ArithOp → String
  | .add => " + "
  | .sub => " - "
  | .mul => " * "

def renderScalarExprTokens (js : JoinedSchema) : ScalarExpr → List SqlToken
  | .col cref => [.raw (renderJoinCol js cref)]
  | .lit v => [.param v]
  | .binOp op l r =>
    [.raw "("] ++ renderScalarExprTokens js l ++ [.raw (renderArithOp op)] ++
      renderScalarExprTokens js r ++ [.raw ")"]
  | .coalesce args =>
    [.raw "COALESCE("] ++ renderArgList args ++ [.raw ")"]
where
  renderArgList : List ScalarExpr → List SqlToken
    | [] => []
    | [e] => renderScalarExprTokens js e
    | e :: rest => renderScalarExprTokens js e ++ [.raw ", "] ++ renderArgList rest

def renderCmpOp : CmpOp → String
  | .eq => " = "
  | .gt => " > "
  | .gte => " >= "
  | .lt => " < "
  | .lte => " <= "

def renderExprSqlTokens (js : JoinedSchema) : ExprSqlNode → List SqlToken
  | .cmp op l r =>
    renderScalarExprTokens js l ++ [.raw (renderCmpOp op)] ++ renderScalarExprTokens js r
  | .isNull e => renderScalarExprTokens js e ++ [.raw " IS NULL"]
  | .isNotNull e => renderScalarExprTokens js e ++ [.raw " IS NOT NULL"]
  | .and l r =>
    [.raw "("] ++ renderExprSqlTokens js l ++ [.raw " AND "] ++
      renderExprSqlTokens js r ++ [.raw ")"]
  | .or l r =>
    [.raw "("] ++ renderExprSqlTokens js l ++ [.raw " OR "] ++
      renderExprSqlTokens js r ++ [.raw ")"]
  | .not inner => [.raw "NOT ("] ++ renderExprSqlTokens js inner ++ [.raw ")"]
  | .constTrue => [.raw "1 = 1"]
  | .constFalse => [.raw "1 = 0"]

inductive AggFunc where
  | countStar
  | countCol (expr : ScalarExpr) (distinct : Bool)
  | sum (expr : ScalarExpr)
  | min (expr : ScalarExpr)
  | max (expr : ScalarExpr)

def nonNullVals (expr : ScalarExpr) (envs : List JoinedEnv) : List Val :=
  (envs.map (evalScalarExpr expr)).filter (fun v => !v.isNull)

def dedupVals : List Val → List Val
  | [] => []
  | v :: rest =>
    let tail := dedupVals rest
    if tail.contains v then tail else v :: tail

def sumIntVals : List Val → Option Int
  | [] => none
  | .int n :: rest =>
    match sumIntVals rest with
    | none => some n
    | some acc => some (n + acc)
  | _ :: rest => sumIntVals rest

def minIntVals : List Val → Option Int
  | [] => none
  | .int n :: rest =>
    match minIntVals rest with
    | none => some n
    | some acc => some (if n < acc then n else acc)
  | _ :: rest => minIntVals rest

def maxIntVals : List Val → Option Int
  | [] => none
  | .int n :: rest =>
    match maxIntVals rest with
    | none => some n
    | some acc => some (if n > acc then n else acc)
  | _ :: rest => maxIntVals rest

def evalAggRaw (agg : AggFunc) (envs : List JoinedEnv) : Val :=
  match agg with
  | .countStar => .int envs.length
  | .countCol e false => .int (nonNullVals e envs).length
  | .countCol e true => .int (dedupVals (nonNullVals e envs)).length
  | .sum e =>
    match sumIntVals (nonNullVals e envs) with
    | some total => .int total
    | none => .null
  | .min e =>
    match minIntVals (nonNullVals e envs) with
    | some m => .int m
    | none => .null
  | .max e =>
    match maxIntVals (nonNullVals e envs) with
    | some m => .int m
    | none => .null

def evalAggWithDefault (agg : AggFunc) (defaultVal : Option Val) (envs : List JoinedEnv) : Val :=
  let raw := evalAggRaw agg envs
  match defaultVal with
  | none => raw
  | some d => if raw.isNull then d else raw

def renderAggTokens (js : JoinedSchema) (agg : AggFunc) (defaultVal : Option Val)
    (alias : String) : List SqlToken :=
  let inner :=
    match agg with
    | .countStar => [.raw "COUNT(*)"]
    | .countCol e false => [.raw "COUNT("] ++ renderScalarExprTokens js e ++ [.raw ")"]
    | .countCol e true => [.raw "COUNT(DISTINCT "] ++ renderScalarExprTokens js e ++ [.raw ")"]
    | .sum e => [.raw "SUM("] ++ renderScalarExprTokens js e ++ [.raw ")"]
    | .min e => [.raw "MIN("] ++ renderScalarExprTokens js e ++ [.raw ")"]
    | .max e => [.raw "MAX("] ++ renderScalarExprTokens js e ++ [.raw ")"]
  let wrapped :=
    match defaultVal with
    | none => inner
    | some d => [.raw "COALESCE("] ++ inner ++ [.raw ", ", .param d, .raw ")"]
  wrapped ++ [.raw s!" AS {quoteIdent alias}"]

structure ExprQueryRequest where
  supportedVendor : Bool
  concreteNonProxyModels : Bool
  singleHopOrLocalOnly : Bool
  supportedExpressionsOnly : Bool
  noUnsupportedAggregates : Bool
  noExtraOrRaw : Bool
  noDirectQueryAccess : Bool
  deriving DecidableEq, Repr

def SupportedExprQuery (req : ExprQueryRequest) : Prop :=
  req.supportedVendor = true ∧
  req.concreteNonProxyModels = true ∧
  req.singleHopOrLocalOnly = true ∧
  req.supportedExpressionsOnly = true ∧
  req.noUnsupportedAggregates = true ∧
  req.noExtraOrRaw = true ∧
  req.noDirectQueryAccess = true

def routeExprQuery (req : ExprQueryRequest) : RouteDecision :=
  if !req.supportedVendor then .fallbackDjango .unsupportedVendor
  else if !req.concreteNonProxyModels then .fallbackDjango .modelInheritanceOrProxy
  else if !req.singleHopOrLocalOnly then .fallbackDjango .hasJoinsOrRelations
  else if !req.supportedExpressionsOnly then .fallbackDjango .hasAnnotationsOrExpressions
  else if !req.noUnsupportedAggregates then .fallbackDjango .hasAnnotationsOrExpressions
  else if !req.noExtraOrRaw then .fallbackDjango .hasExtraOrRaw
  else if !req.noDirectQueryAccess then .fallbackDjango .directQueryAccess
  else .native

end Stochelo
