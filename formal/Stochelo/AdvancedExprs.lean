import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Joins
import Stochelo.Expressions

namespace Stochelo

/-- String and NULL-handling scalar functions. -/
def evalLower : Val → Val
  | .str s => .str s.toLower
  | _ => .null

def evalUpper : Val → Val
  | .str s => .str s.toUpper
  | _ => .null

def evalLength : Val → Val
  | .str s => .int (Int.ofNat s.length)
  | _ => .null

def evalNullIf (a b : Val) : Val :=
  match a with
  | .null => .null
  | _ => if a == b then .null else a

def valToConcatStr : Val → String
  | .str s => s
  | .null => ""
  | .int n => toString n
  | .bool b => if b then "1" else "0"

def evalConcat (vals : List Val) : Val :=
  .str (String.join (vals.map valToConcatStr))

/-- Extended scalar expressions supporting string/NULL functions and `CASE WHEN`. -/
inductive AdvScalarExpr where
  | col (c : ColRef)
  | lit (v : Val)
  | binOp (op : ArithOp) (left right : AdvScalarExpr)
  | coalesce (args : List AdvScalarExpr)
  | lower (inner : AdvScalarExpr)
  | upper (inner : AdvScalarExpr)
  | length (inner : AdvScalarExpr)
  | nullIf (a b : AdvScalarExpr)
  | concat (args : List AdvScalarExpr)
  | caseWhen (branches : List (ExprFilterNode × AdvScalarExpr)) (default : AdvScalarExpr)

mutual
  def evalAdvExprList (env : JoinedEnv) : List AdvScalarExpr → List Val
    | [] => []
    | e :: rest => evalAdvExpr e env :: evalAdvExprList env rest

  def evalAdvCoalesce (env : JoinedEnv) : List AdvScalarExpr → Val
    | [] => .null
    | e :: rest =>
      let v := evalAdvExpr e env
      if v.isNull then evalAdvCoalesce env rest else v

  def evalCaseBranches (env : JoinedEnv) :
      List (ExprFilterNode × AdvScalarExpr) → Option Val
    | [] => none
    | (cond, res) :: rest =>
      if evalExprFilterDjango cond env then some (evalAdvExpr res env)
      else evalCaseBranches env rest

  def evalAdvExpr : AdvScalarExpr → JoinedEnv → Val
    | .col c, env => evalColRef env c
    | .lit v, _ => v
    | .binOp op l r, env => evalArithOp op (evalAdvExpr l env) (evalAdvExpr r env)
    | .coalesce args, env => evalAdvCoalesce env args
    | .lower inner, env => evalLower (evalAdvExpr inner env)
    | .upper inner, env => evalUpper (evalAdvExpr inner env)
    | .length inner, env => evalLength (evalAdvExpr inner env)
    | .nullIf a b, env => evalNullIf (evalAdvExpr a env) (evalAdvExpr b env)
    | .concat args, env => evalConcat (evalAdvExprList env args)
    | .caseWhen branches default, env =>
      match evalCaseBranches env branches with
      | some v => v
      | none => evalAdvExpr default env
end

mutual
  def advCoalesceCanBeNull (js : JoinedSchema) : List AdvScalarExpr → Bool
    | [] => true
    | e :: rest => advExprCanBeNull js e && advCoalesceCanBeNull js rest

  def caseBranchesCanBeNull (js : JoinedSchema) : List (ExprFilterNode × AdvScalarExpr) → Bool
    | [] => false
    | (_, res) :: rest => advExprCanBeNull js res || caseBranchesCanBeNull js rest

  def advExprCanBeNull (js : JoinedSchema) : AdvScalarExpr → Bool
    | .col c => js.colRefNullable c
    | .lit v => v.isNull
    | .binOp _ l r => advExprCanBeNull js l || advExprCanBeNull js r
    | .coalesce args => advCoalesceCanBeNull js args
    | .lower inner => advExprCanBeNull js inner
    | .upper inner => advExprCanBeNull js inner
    | .length inner => advExprCanBeNull js inner
    | .nullIf _ _ => true
    | .concat _ => false
    | .caseWhen branches default =>
      advExprCanBeNull js default || caseBranchesCanBeNull js branches
end

/-- Correlated subquery specification against an inner table, where inner rows are filtered
by a predicate that can reference both the inner row and the outer row (`OuterRef`). -/
def evalExistsSubquery (innerRows : List Row) (pred : Row → Row → Bool) (outerRow : Row) : Bool :=
  innerRows.any (fun inner => pred outerRow inner)

def evalExistsSql (innerRows : List Row) (pred : Row → Row → Bool) (outerRow : Row) : TriBool :=
  TriBool.ofBool (evalExistsSubquery innerRows pred outerRow)

def evalScalarSubquery
    (innerRows : List Row) (pred : Row → Row → Bool)
    (projectCol : String) (outerRow : Row) : Val :=
  match innerRows.find? (fun inner => pred outerRow inner) with
  | some hit => hit projectCol
  | none => .null

/-- SQL 3-valued `x IN (SELECT col FROM inner)` semantics (preserves NULLs returned by subquery). -/
def evalInSubquerySql (lhs : Val) : List Val → TriBool
  | [] => .f
  | v :: rest => TriBool.or (Val.sqlEq lhs v) (evalInSubquerySql lhs rest)

/-- Routing request for advanced expressions and subqueries. -/
structure AdvancedExprRouteRequest where
  supportedVendor : Bool
  concreteNonProxyModels : Bool
  supportedAdvExpressionsOnly : Bool
  subqueryValidSingleColOrExists : Bool
  noNullableNotInSubquery : Bool
  standardOutputFieldCoercion : Bool
  standardHydration : Bool
  deriving DecidableEq, Repr

inductive AdvancedExprRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeAdvancedExprQuery (req : AdvancedExprRouteRequest) : AdvancedExprRouteDecision :=
  if req.supportedVendor &&
     req.concreteNonProxyModels &&
     req.supportedAdvExpressionsOnly &&
     req.subqueryValidSingleColOrExists &&
     req.noNullableNotInSubquery &&
     req.standardOutputFieldCoercion &&
     req.standardHydration then
    .native
  else
    .fallbackDjango

end Stochelo
