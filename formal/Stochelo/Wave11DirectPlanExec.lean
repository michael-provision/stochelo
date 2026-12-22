import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 11 Direct Rust Plan Execution and Persistent Op Log (`Wave11DirectPlanExec.lean`)

Executable specifications for Wave 11 Branch 1:
1. Direct dialect-native SQL placeholder emission (`?` for SQLite, `$1..$N` for PostgreSQL)
   compared to `%s` compilation followed by `rewrite_django_sql`.
2. Fused single-crossing `exec_plan_*` execution and routing compared to the two-step
   `compile_*` + `wire_exec_*` + cursor fallback pipeline, including empty short-circuits,
   debug/wrapper guards, deferred/naive-datetime fallback, and error propagation.
3. Direct `exec_plan_get_pk` (`LIMIT 2`) equivalence to `filter(pk=v).get()` (`LIMIT 21`),
   uniqueness invariants, and unfiltered base queryset gating preconditions.
4. O(1) persistent cons-cell `_native_ops` algebraic equivalence to flat list append,
   iterative predicates, length preservation, and iterative deep copy.
-/

/-! ### 1. Direct Dialect-Native SQL Compilation vs `%s` + `rewrite_django_sql` -/

inductive W11Dialect where
  | sqlite
  | postgres
  deriving DecidableEq, Repr

inductive W11SqlParam where
  | intVal (n : Int)
  | strVal (s : String)
  | boolVal (b : Bool)
  | nullVal
  | bytesVal (len : Nat)
  | deferredPrep
  | naiveDateTime
  deriving DecidableEq, Repr

inductive W11WireParam where
  | intVal (n : Int)
  | strVal (s : String)
  | boolVal (b : Bool)
  | nullVal
  | bytesVal (len : Nat)
  deriving DecidableEq, Repr

def W11SqlParam.isPrimitive : W11SqlParam → Bool
  | .deferredPrep => false
  | .naiveDateTime => false
  | _ => true

def sqlParamToWire (p : W11SqlParam) (d : W11Dialect) (pgGuardNaiveDt : Bool) : Option W11WireParam :=
  match p with
  | .intVal n => some (.intVal n)
  | .strVal s => some (.strVal s)
  | .boolVal b => some (.boolVal b)
  | .nullVal => some .nullVal
  | .bytesVal len => some (.bytesVal len)
  | .deferredPrep => none
  | .naiveDateTime =>
    match d with
    | .sqlite => some (.strVal "naive_dt")
    | .postgres => if pgGuardNaiveDt then none else some (.strVal "naive_dt")

def sqlParamsToWire (ps : List W11SqlParam) (d : W11Dialect) (pgGuardNaiveDt : Bool) :
    Option (List W11WireParam) :=
  match ps with
  | [] => some []
  | p :: rest =>
    match sqlParamToWire p d pgGuardNaiveDt, sqlParamsToWire rest d pgGuardNaiveDt with
    | some w, some ws => some (w :: ws)
    | _, _ => none

inductive SqlChunk where
  | lit (chars : List Char)
  | pctEscape
  | param (p : W11SqlParam)
  deriving DecidableEq, Repr

def isPlainSqlChar (c : Char) : Bool :=
  c != '%' && c != '\'' && c != '"'

def isPlainSqlChars (cs : List Char) : Bool :=
  cs.all isPlainSqlChar

def wellFormedTemplate (chunks : List SqlChunk) : Bool :=
  chunks.all (fun ch =>
    match ch with
    | .lit cs => isPlainSqlChars cs
    | .pctEscape => true
    | .param _ => true)

def renderDjangoChars : List SqlChunk → List Char × List W11SqlParam
  | [] => ([], [])
  | .lit cs :: rest =>
    let (s, ps) := renderDjangoChars rest
    (cs ++ s, ps)
  | .pctEscape :: rest =>
    let (s, ps) := renderDjangoChars rest
    ('%' :: '%' :: s, ps)
  | .param p :: rest =>
    let (s, ps) := renderDjangoChars rest
    ('%' :: 's' :: s, p :: ps)

def placeholderChars (d : W11Dialect) (idx : Nat) : List Char :=
  match d with
  | .sqlite => ['?']
  | .postgres => '$' :: (toString idx).toList

def renderDirectCharsAux (d : W11Dialect) : List SqlChunk → Nat → List Char × List W11SqlParam × Nat
  | [], idx => ([], [], idx)
  | .lit cs :: rest, idx =>
    let (s, ps, nextIdx) := renderDirectCharsAux d rest idx
    (cs ++ s, ps, nextIdx)
  | .pctEscape :: rest, idx =>
    let (s, ps, nextIdx) := renderDirectCharsAux d rest idx
    ('%' :: s, ps, nextIdx)
  | .param p :: rest, idx =>
    let (s, ps, nextIdx) := renderDirectCharsAux d rest (idx + 1)
    (placeholderChars d idx ++ s, p :: ps, nextIdx)

def renderDirectChars (d : W11Dialect) (chunks : List SqlChunk) : List Char × List W11SqlParam :=
  let (s, ps, _) := renderDirectCharsAux d chunks 1
  (s, ps)

def rewriteQuotedLoop (quote : Char) : List Char → List Char × List Char
  | [] => ([], [])
  | c :: rest =>
    if c == quote then
      match rest with
      | c2 :: rest2 =>
        if c2 == quote then
          let (taken, rem) := rewriteQuotedLoop quote rest2
          (c :: c2 :: taken, rem)
        else
          ([c], rest)
      | [] => ([c], [])
    else
      let (taken, rem) := rewriteQuotedLoop quote rest
      (c :: taken, rem)

private theorem rewriteQuotedLoop_rem_le (quote : Char) :
    ∀ cs : List Char, (rewriteQuotedLoop quote cs).2.length ≤ cs.length
  | [] => by simp [rewriteQuotedLoop]
  | c :: rest => by
    unfold rewriteQuotedLoop
    cases h1 : (c == quote) with
    | false =>
      have h := rewriteQuotedLoop_rem_le quote rest
      simp only [Bool.false_eq_true, ↓reduceIte, List.length_cons]
      omega
    | true =>
      simp only [↓reduceIte]
      cases rest with
      | nil => simp
      | cons c2 rest2 =>
        cases h2 : (c2 == quote) with
        | false =>
          simp only [h2, Bool.false_eq_true, ↓reduceIte, List.length_cons]
          omega
        | true =>
          have h := rewriteQuotedLoop_rem_le quote rest2
          simp only [h2, ↓reduceIte, List.length_cons]
          omega

def rewriteDjangoCharsAux (d : W11Dialect) : List Char → Nat → List Char × Nat
  | [], idx => ([], idx)
  | '\'' :: rest, idx =>
    let q := rewriteQuotedLoop '\'' rest
    let r := rewriteDjangoCharsAux d q.2 idx
    ('\'' :: q.1 ++ r.1, r.2)
  | '"' :: rest, idx =>
    let q := rewriteQuotedLoop '"' rest
    let r := rewriteDjangoCharsAux d q.2 idx
    ('"' :: q.1 ++ r.1, r.2)
  | '%' :: '%' :: rest, idx =>
    let r := rewriteDjangoCharsAux d rest idx
    ('%' :: r.1, r.2)
  | '%' :: 's' :: rest, idx =>
    let r := rewriteDjangoCharsAux d rest (idx + 1)
    (placeholderChars d idx ++ r.1, r.2)
  | c :: rest, idx =>
    let r := rewriteDjangoCharsAux d rest idx
    (c :: r.1, r.2)
termination_by cs _ => cs.length
decreasing_by
  · have h := rewriteQuotedLoop_rem_le '\'' rest
    simp_wf; omega
  · have h := rewriteQuotedLoop_rem_le '"' rest
    simp_wf; omega
  · simp_wf; omega
  · simp_wf; omega
  · simp_wf

/-! ### 2. Fused `exec_plan_*` Routing and Execution Model -/

inductive W11ExecKind where
  | models
  | modelsWithRelations
  | values
  | valuesList
  | count
  | existsOp
  | first
  deriving DecidableEq, Repr

inductive W11Result where
  | rows (n : Nat)
  | countVal (n : Nat)
  | existsVal (b : Bool)
  deriving DecidableEq, Repr

def W11ExecKind.emptyResult : W11ExecKind → W11Result
  | .models => .rows 0
  | .modelsWithRelations => .rows 0
  | .values => .rows 0
  | .valuesList => .rows 0
  | .count => .countVal 0
  | .existsOp => .existsVal false
  | .first => .rows 0

structure W11RouteEnv where
  directDriverEnabled : Bool
  isUnifiedConn : Bool
  isDebugOrLogged : Bool
  hasExecuteWrappers : Bool
  hasCustomConverters : Bool
  isMti : Bool
  canHydrateNatively : Bool
  dialect : W11Dialect
  pgGuardNaiveDt : Bool
  deriving DecidableEq, Repr

def canUseDirectPlanWire (env : W11RouteEnv) : Bool :=
  env.directDriverEnabled
    && env.isUnifiedConn
    && !env.isDebugOrLogged
    && !env.hasExecuteWrappers
    && !env.hasCustomConverters
    && !env.isMti
    && env.canHydrateNatively

structure W11CompiledPlan where
  kind : W11ExecKind
  emptyResultSet : Bool
  params : List W11SqlParam
  deriving DecidableEq, Repr

inductive W11ExecOutcome where
  | ok (res : W11Result) (emptyShortCircuit : Bool) (wireIncremented : Bool)
  | err (msg : String)
  deriving DecidableEq, Repr

structure W11BackendOracle where
  execWire : W11ExecKind → List W11WireParam → Except String W11Result
  execCursor : W11ExecKind → List W11SqlParam → Except String W11Result

def W11BackendOracle.WireCursorConsistent (o : W11BackendOracle) (env : W11RouteEnv) : Prop :=
  ∀ (k : W11ExecKind) (ps : List W11SqlParam) (ws : List W11WireParam),
    sqlParamsToWire ps env.dialect env.pgGuardNaiveDt = some ws →
    o.execWire k ws = o.execCursor k ps

def execViaCursor (o : W11BackendOracle) (p : W11CompiledPlan) : W11ExecOutcome :=
  match o.execCursor p.kind p.params with
  | .ok res => .ok res false false
  | .error e => .err e

def execTwoStepRef (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan) :
    W11ExecOutcome :=
  if p.emptyResultSet then
    .ok p.kind.emptyResult true false
  else if canUseDirectPlanWire env then
    match sqlParamsToWire p.params env.dialect env.pgGuardNaiveDt with
    | none => execViaCursor o p
    | some ws =>
      match o.execWire p.kind ws with
      | .ok res => .ok res false true
      | .error _ => execViaCursor o p
  else
    execViaCursor o p

def tryExecPlanDirect (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan) :
    Option W11ExecOutcome :=
  if !canUseDirectPlanWire env then
    none
  else if p.emptyResultSet then
    some (.ok p.kind.emptyResult true false)
  else
    match sqlParamsToWire p.params env.dialect env.pgGuardNaiveDt with
    | none => none
    | some ws =>
      match o.execWire p.kind ws with
      | .ok res => some (.ok res false true)
      | .error _ => none

def execPlanFused (env : W11RouteEnv) (o : W11BackendOracle) (p : W11CompiledPlan) :
    W11ExecOutcome :=
  match tryExecPlanDirect env o p with
  | some outcome => outcome
  | none => execTwoStepRef env o p

/-! ### 3. Direct `exec_plan_get_pk` (`LIMIT 2`) vs `filter(pk=v).get()` (`LIMIT 21`) -/

structure W11Row where
  pk : Val
  payload : Int
  deriving DecidableEq, Repr

inductive W11GetOutcome where
  | found (row : W11Row)
  | doesNotExist
  | multipleObjectsReturned
  deriving DecidableEq, Repr

def classifyGetRows : List W11Row → W11GetOutcome
  | [] => .doesNotExist
  | [r] => .found r
  | _ :: _ :: _ => .multipleObjectsReturned

def execGetPkLimit2 (rows : List W11Row) (pkVal : Val) : W11GetOutcome :=
  let matched := (rows.filter (fun r => r.pk == pkVal)).take 2
  classifyGetRows matched

def filterGetRef (rows : List W11Row) (pkVal : Val) : W11GetOutcome :=
  let matched := (rows.filter (fun r => r.pk == pkVal)).take 21
  classifyGetRows matched

structure W11GetPkGate where
  opsEmpty : Bool
  isBasePlan : Bool
  isModelIterable : Bool
  noSelectRelated : Bool
  noPrefetch : Bool
  noKnownRelated : Bool
  noDeferred : Bool
  noForUpdate : Bool
  noSubqueryDbs : Bool
  notMti : Bool
  isPkSpec : Bool
  deriving DecidableEq, Repr

def canUseGetPkFastPath (g : W11GetPkGate) : Bool :=
  g.opsEmpty
    && g.isBasePlan
    && g.isModelIterable
    && g.noSelectRelated
    && g.noPrefetch
    && g.noKnownRelated
    && g.noDeferred
    && g.noForUpdate
    && g.noSubqueryDbs
    && g.notMti
    && g.isPkSpec

def dispatchGetPk
    (g : W11GetPkGate)
    (env : W11RouteEnv)
    (rows : List W11Row)
    (pkVal : Val) : W11GetOutcome :=
  if canUseGetPkFastPath g && canUseDirectPlanWire env then
    execGetPkLimit2 rows pkVal
  else
    filterGetRef rows pkVal

/-! ### 4. O(1) Persistent Cons-Cell Op Log -/

inductive OpLog (α : Type) where
  | empty : OpLog α
  | cons (prev : OpLog α) (op : α) : OpLog α
  deriving DecidableEq, Repr

def pushOp {α : Type} (log : OpLog α) (op : α) : OpLog α :=
  .cons log op

def hasOps {α : Type} : OpLog α → Bool
  | .empty => false
  | .cons _ _ => true

def opLogDepth {α : Type} : OpLog α → Nat
  | .empty => 0
  | .cons prev _ => opLogDepth prev + 1

def iterOpsAcc {α : Type} : OpLog α → List α → List α
  | .empty, acc => acc
  | .cons prev op, acc => iterOpsAcc prev (op :: acc)

def iterOps {α : Type} (log : OpLog α) : List α :=
  iterOpsAcc log []

def hasOpWhere {α : Type} (p : α → Bool) : OpLog α → Bool
  | .empty => false
  | .cons prev op => if p op then true else hasOpWhere p prev

def buildFromList {α : Type} : List α → OpLog α → OpLog α
  | [], acc => acc
  | op :: rest, acc => buildFromList rest (.cons acc op)

def deepcopyOpLog {α : Type} (f : α → α) (log : OpLog α) : OpLog α :=
  buildFromList ((iterOps log).map f) .empty

end Stochelo
