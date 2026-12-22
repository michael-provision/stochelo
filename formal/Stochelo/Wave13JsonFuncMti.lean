import Stochelo.Semantics

namespace Stochelo.Wave13JsonFuncMti

/-!
# Wave 13 JSON Containment, Extended Functions, Generic Func, and MTI/Proxy Specifications

Executable formal specifications inside `namespace Stochelo.Wave13JsonFuncMti`:
1. JSONB `@>` / `<@` containment semantics, 3VL null-guard soundness under negation,
   SQLite `NotSupportedError` guard, and PostgreSQL `ArrayField` containment/overlap/length.
2. Generic standard `Func` allowlist soundness (identifier safety, override rejection,
   template/extra guards, arity preservation, conservative nullability).
3. Extended math and text `db_functions` dialect compilation parity (including
   `FixDecimalInputMixin` casts on PostgreSQL, `Round` negative precision on SQLite,
   `Ord`/`SHA*` dialect mapping, and `Collate` identifier safety).
4. Proxy-over-MTI schema resolution, chained FK `target_field` unwrapping, MTI
   `only()`/`defer()` projection preservation, and linear MTI `create()` PK propagation.
-/

/-! ### 1. JSONB Containment, 3VL Negation Guard, SQLite Guard, and PG Array Ops -/

inductive Dialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive TriBool where
  | t
  | f
  | u
  deriving DecidableEq, Repr

def triNot : TriBool → TriBool
  | .t => .f
  | .f => .t
  | .u => .u

def triAnd : TriBool → TriBool → TriBool
  | .f, _ => .f
  | _, .f => .f
  | .t, .t => .t
  | _, _ => .u

inductive JsonVal where
  | jNull
  | jBool (b : Bool)
  | jInt (n : Int)
  | jStr (s : String)
  | jArray (elems : List JsonVal)
  | jObj (entries : List (String × JsonVal))
  deriving Repr

mutual
  def jsonContains (a b : JsonVal) : Bool :=
    match a, b with
    | .jNull, .jNull => true
    | .jBool x, .jBool y => x == y
    | .jInt x, .jInt y => x == y
    | .jStr x, .jStr y => x == y
    | .jArray xs, .jArray ys => jsonArrayContainsAll xs ys
    | .jObj xs, .jObj ys => jsonObjContainsAll xs ys
    | _, _ => false

  def jsonArrayContainsElem (xs : List JsonVal) (target : JsonVal) : Bool :=
    match xs with
    | [] => false
    | x :: rest => jsonContains x target || jsonArrayContainsElem rest target

  def jsonArrayContainsAll (xs ys : List JsonVal) : Bool :=
    match ys with
    | [] => true
    | y :: rest => jsonArrayContainsElem xs y && jsonArrayContainsAll xs rest

  def jsonObjContainsEntry (xs : List (String × JsonVal)) (k : String) (v : JsonVal) : Bool :=
    match xs with
    | [] => false
    | (xk, xv) :: rest =>
      (xk == k && jsonContains xv v) || jsonObjContainsEntry rest k v

  def jsonObjContainsAll (xs ys : List (String × JsonVal)) : Bool :=
    match ys with
    | [] => true
    | (k, v) :: rest => jsonObjContainsEntry xs k v && jsonObjContainsAll xs rest
end

def jsonContainedBy (a b : JsonVal) : Bool :=
  jsonContains b a

def evalJsonContains3VL (lhs : Option JsonVal) (rhs : JsonVal) : TriBool :=
  match lhs with
  | none => .u
  | some v => if jsonContains v rhs then .t else .f

def evalJsonContainedBy3VL (lhs : Option JsonVal) (rhs : JsonVal) : TriBool :=
  match lhs with
  | none => .u
  | some v => if jsonContainedBy v rhs then .t else .f

def evalIsNotNull {α : Type} : Option α → TriBool
  | none => .f
  | some _ => .t

def djangoExcludeContains (lhs : Option JsonVal) (rhs : JsonVal) : Bool :=
  match lhs with
  | none => true
  | some v => !jsonContains v rhs

def djangoExcludeContainedBy (lhs : Option JsonVal) (rhs : JsonVal) : Bool :=
  match lhs with
  | none => true
  | some v => !jsonContainedBy v rhs

def sqlTruthAccepts : TriBool → Bool
  | .t => true
  | .f => false
  | .u => false

inductive JsonOpKind where
  | contains
  | containedBy
  | exact
  | hasKey
  deriving DecidableEq, Repr

inductive CompileOutcome where
  | ok (sqlOp : String)
  | notSupported (msg : String)
  | valueError (msg : String)
  deriving DecidableEq, Repr

def compileJsonLookupOp (d : Dialect) (op : JsonOpKind) : CompileOutcome :=
  match d, op with
  | .sqlite, .contains =>
    .notSupported "contains lookup is not supported on this database backend."
  | .sqlite, .containedBy =>
    .notSupported "contained_by lookup is not supported on this database backend."
  | .postgres, .contains => .ok "@>"
  | .postgres, .containedBy => .ok "<@"
  | _, .exact => .ok "="
  | .sqlite, .hasKey => .ok "JSON_TYPE IS NOT NULL"
  | .postgres, .hasKey => .ok "?"

def evalPgArrayLen {α : Type} : Option (List α) → Option Nat
  | none => none
  | some xs => some xs.length

def pgArrContains {α : Type} [BEq α] (a b : List α) : Bool :=
  b.all (fun y => a.any (fun x => x == y))

def pgArrContainedBy {α : Type} [BEq α] (a b : List α) : Bool :=
  pgArrContains b a

def pgArrOverlap {α : Type} [BEq α] (a b : List α) : Bool :=
  a.any (fun x => b.any (fun y => x == y))

/-! ### 2. Generic Standard `Func` Allowlist Soundness -/

def isAsciiAlpha (c : Char) : Bool :=
  ('a' ≤ c && c ≤ 'z') || ('A' ≤ c && c ≤ 'Z')

def isAsciiDigit (c : Char) : Bool :=
  '0' ≤ c && c ≤ '9'

def isIdentStart (c : Char) : Bool :=
  isAsciiAlpha c || c == '_'

def isIdentCont (c : Char) : Bool :=
  isAsciiAlpha c || isAsciiDigit c || c == '_'

def isValidSqlIdentChars : List Char → Bool
  | [] => false
  | c :: cs => isIdentStart c && cs.all isIdentCont

def isValidSqlIdent (s : String) : Bool :=
  isValidSqlIdentChars s.toList

def isCollationChar (c : Char) : Bool :=
  isAsciiAlpha c || isAsciiDigit c || c == '_' || c == '-'

def isValidCollationName (s : String) : Bool :=
  let cs := s.toList
  !cs.isEmpty && cs.all isCollationChar

structure FuncMeta where
  overridesAsSql : Bool
  overridesAsSqlite : Bool
  overridesAsPg : Bool
  overridesResolve : Bool
  overridesCopy : Bool
  template : String
  argJoiner : String
  extraKeys : List String
  funcName : String
  args : List String
  deriving DecidableEq, Repr

def isGenericFuncAllowed (f : FuncMeta) : Bool :=
  !f.overridesAsSql
    && !f.overridesAsSqlite
    && !f.overridesAsPg
    && !f.overridesResolve
    && !f.overridesCopy
    && f.template == "%(function)s(%(expressions)s)"
    && f.argJoiner == ", "
    && f.extraKeys.all (fun k => k == "function")
    && isValidSqlIdent f.funcName

structure CompiledFuncCall where
  fnName : String
  compiledArgs : List String
  canBeNull : Bool
  deriving DecidableEq, Repr

def compileGenericFunc (f : FuncMeta) : Option CompiledFuncCall :=
  if isGenericFuncAllowed f then
    some { fnName := f.funcName, compiledArgs := f.args, canBeNull := true }
  else
    none

/-! ### 3. Extended Math & Text Functions Dialect Parity -/

inductive NumKind where
  | int
  | float
  | decimal
  deriving DecidableEq, Repr

inductive MathOp where
  | ceil | floor | round | sqrt | sign | exp | ln | log
  | radians | degrees | sin | cos | tan | asin | acos | atan | atan2 | cot | pi
  deriving DecidableEq, Repr

def mathOpArity : MathOp → Nat
  | .pi => 0
  | .log | .atan2 | .round => 2
  | _ => 1

def mathOpSqlName : MathOp → String
  | .ceil => "CEILING"
  | .floor => "FLOOR"
  | .round => "ROUND"
  | .sqrt => "SQRT"
  | .sign => "SIGN"
  | .exp => "EXP"
  | .ln => "LN"
  | .log => "LOG"
  | .radians => "RADIANS"
  | .degrees => "DEGREES"
  | .sin => "SIN"
  | .cos => "COS"
  | .tan => "TAN"
  | .asin => "ASIN"
  | .acos => "ACOS"
  | .atan => "ATAN"
  | .atan2 => "ATAN2"
  | .cot => "COT"
  | .pi => "PI"

def mathOpFixDecimalPg (op : MathOp) (k : NumKind) : Bool :=
  match op, k with
  | .log, .float => true
  | .round, .float => true
  | _, _ => false

def compileRoundPrecision (d : Dialect) (prec : Int) : CompileOutcome :=
  if d == .sqlite && prec < 0 then
    .valueError "SQLite does not support negative precision."
  else
    .ok "ROUND"

inductive TextOp where
  | lpad | rpad | ord | md5 | sha1 | sha224 | sha256 | sha384 | sha512
  deriving DecidableEq, Repr

def textOpArity : TextOp → Nat
  | .lpad | .rpad => 3
  | _ => 1

def compileTextOpTemplate (d : Dialect) (op : TextOp) : String :=
  match d, op with
  | .sqlite, .lpad => "LPAD"
  | .postgres, .lpad => "LPAD"
  | .sqlite, .rpad => "RPAD"
  | .postgres, .rpad => "RPAD"
  | .sqlite, .ord => "UNICODE"
  | .postgres, .ord => "ASCII"
  | _, .md5 => "MD5"
  | .sqlite, .sha1 => "SHA1"
  | .postgres, .sha1 => "ENCODE(DIGEST(..., 'sha1'), 'hex')"
  | .sqlite, .sha224 => "SHA224"
  | .postgres, .sha224 => "ENCODE(DIGEST(..., 'sha224'), 'hex')"
  | .sqlite, .sha256 => "SHA256"
  | .postgres, .sha256 => "ENCODE(DIGEST(..., 'sha256'), 'hex')"
  | .sqlite, .sha384 => "SHA384"
  | .postgres, .sha384 => "ENCODE(DIGEST(..., 'sha384'), 'hex')"
  | .sqlite, .sha512 => "SHA512"
  | .postgres, .sha512 => "ENCODE(DIGEST(..., 'sha512'), 'hex')"

/-! ### 4. MTI & Proxy Schema Resolution, FK Chain Unwrapping, Defer, and Create -/

structure MtiJoinEdge where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  rightTable : String
  rightCol : String
  deriving DecidableEq, Repr

structure ModelSpec where
  name : String
  table : String
  isProxy : Bool
  concreteModel : String
  pkCol : String
  parentJoins : List MtiJoinEdge
  fields : List String
  deriving DecidableEq, Repr

def resolveProxyOverMti (proxyName : String) (concrete : ModelSpec) : ModelSpec :=
  { name := proxyName
    table := concrete.table
    isProxy := true
    concreteModel := concrete.concreteModel
    pkCol := concrete.pkCol
    parentJoins := concrete.parentJoins
    fields := concrete.fields }

inductive FieldTarget where
  | scalar (typeTag : Nat) (col : String)
  | fkLink (ptrCol : String) (next : FieldTarget)
  deriving DecidableEq, Repr

def unwrapFkTarget : FieldTarget → Nat × String
  | .scalar tag col => (tag, col)
  | .fkLink _ next => unwrapFkTarget next

def isScalarField : FieldTarget → Bool
  | .scalar _ _ => true
  | .fkLink _ _ => false

def projectDeferredFields (pkCol : String) (allFields : List String)
    (mask : List String) : List String :=
  allFields.filter (fun f => f == pkCol || mask.contains f)

structure MtiInsertLevel where
  table : String
  pkCol : String
  ptrCol : Option String
  deriving DecidableEq, Repr

structure MtiCreateInput where
  levelsRootToLeaf : List MtiInsertLevel
  explicitAncestorPkProvided : Bool
  rootPkIsAuto : Bool
  deriving DecidableEq, Repr

def canRunNativeMtiCreate (inp : MtiCreateInput) : Bool :=
  inp.levelsRootToLeaf.length ≥ 2
    && inp.rootPkIsAuto
    && !inp.explicitAncestorPkProvided

def propagateMtiPk (generatedRootPk : Nat) (levels : List MtiInsertLevel) :
    List (String × Nat) :=
  levels.map (fun lvl => (lvl.table, generatedRootPk))

end Stochelo.Wave13JsonFuncMti
