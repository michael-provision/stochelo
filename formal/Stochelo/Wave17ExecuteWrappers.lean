namespace Stochelo.Wave17ExecuteWrappers

/-!
# Wave 17 Native `execute_wrappers` on Direct Rust Wire Specifications

Executable formal model for Wave 17 Branch 1 (`connection.execute_wrappers`
support on the direct Rust wire fast path):
1. Routing between fused SQL-less direct plans, SQL-compiled direct Rust wire
   with `run_with_execute_wrappers`, and Django debug cursor (`CaptureQueriesContext`).
2. Wrapper chain composition (`reversed(wrappers)` LIFO folding) matching
   Django's `CursorWrapper._execute_with_wrappers`.
3. Pure observer wrappers (APM timing/span instrumentation), SQL-mutating
   wrappers (`sqlcommenter` comment injection), param-mutating wrappers,
   aborting/raising blocker wrappers, and short-circuiting wrappers.
4. Zero double-execution and zero silent fallback when a wrapper aborts or
   short-circuits.
-/

/-! ### Part 1: Direct-Wire Routing with `execute_wrappers` -/

inductive WireExecMode where
  | fusedDirectPlan
  | sqlCompiledDirectWire
  | djangoDebugCursor
  | dbapiCursor
  deriving DecidableEq, Repr

structure Wave17RouteConfig where
  directDriverEnabled : Bool
  supportedVendor : Bool
  isUnifiedSession : Bool
  sessionEligible : Bool
  debugCursorOrLogged : Bool
  hasExecuteWrappers : Bool
  typesAndParamsSupported : Bool
  deriving DecidableEq, Repr

def selectWireExecMode (cfg : Wave17RouteConfig) : WireExecMode :=
  if cfg.debugCursorOrLogged then
    .djangoDebugCursor
  else if !cfg.directDriverEnabled || !cfg.supportedVendor || !cfg.typesAndParamsSupported then
    .dbapiCursor
  else if !(cfg.isUnifiedSession || cfg.sessionEligible) then
    .dbapiCursor
  else if cfg.hasExecuteWrappers then
    .sqlCompiledDirectWire
  else if cfg.isUnifiedSession then
    .fusedDirectPlan
  else
    .sqlCompiledDirectWire

/-! ### Part 2: Wrapper Chain & Direct-Wire Execution Semantics -/

structure QueryReq where
  sql : String
  params : List String
  many : Bool
  deriving DecidableEq, Repr

inductive ExecOutcome where
  | wireOk (sql : String) (params : List String) (rows : Nat)
  | fallbackOk (sql : String) (params : List String) (rows : Nat)
  | shortCircuited
  | raised (err : String)
  deriving DecidableEq, Repr

structure ExecState where
  trace : List String
  dbExecCount : Nat
  executedSql : Option String
  executedParams : Option (List String)
  outcome : ExecOutcome
  deriving DecidableEq, Repr

inductive WrapperAction where
  | observe (tag : String)
  | mutateSql (tag : String) (transform : String → String)
  | mutateParams (tag : String) (transform : List String → List String)
  | blockRaise (tag : String) (err : String)
  | shortCircuit (tag : String)

def isPureObserver : WrapperAction → Bool
  | .observe _ => true
  | _ => false

def rustBaseExecutor (rowCount : String → List String → Nat) (req : QueryReq) : ExecState :=
  if req.many then
    { trace := ["db:fallback"]
      dbExecCount := 1
      executedSql := some req.sql
      executedParams := some req.params
      outcome := .fallbackOk req.sql req.params (rowCount req.sql req.params) }
  else
    { trace := ["db:wire"]
      dbExecCount := 1
      executedSql := some req.sql
      executedParams := some req.params
      outcome := .wireOk req.sql req.params (rowCount req.sql req.params) }

def applyWrapper (w : WrapperAction) (next : QueryReq → ExecState) (req : QueryReq) : ExecState :=
  match w with
  | .observe tag =>
    let inner := next req
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ ["exit:" ++ tag] }
  | .mutateSql tag f =>
    let inner := next { req with sql := f req.sql }
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ ["exit:" ++ tag] }
  | .mutateParams tag g =>
    let inner := next { req with params := g req.params }
    { inner with trace := ("enter:" ++ tag) :: inner.trace ++ ["exit:" ++ tag] }
  | .blockRaise tag err =>
    { trace := ["enter:" ++ tag, "raise:" ++ err]
      dbExecCount := 0
      executedSql := none
      executedParams := none
      outcome := .raised err }
  | .shortCircuit tag =>
    { trace := ["enter:" ++ tag, "short_circuit:" ++ tag]
      dbExecCount := 0
      executedSql := none
      executedParams := none
      outcome := .shortCircuited }

/-- Django's `CursorWrapper._execute_with_wrappers` LIFO composition:
`for wrapper in reversed(wrappers): executor = functools.partial(wrapper, executor)`. -/
def djangoCompose (wrappers : List WrapperAction) (base : QueryReq → ExecState) :
    QueryReq → ExecState :=
  wrappers.reverse.foldl (fun acc w => applyWrapper w acc) base

/-- Direct-wire `run_with_execute_wrappers`: skips wrapper machinery when empty,
otherwise runs the exact LIFO wrapper chain around the Rust wire executor. -/
def runWithExecuteWrappers
    (wrappers : List WrapperAction)
    (rowCount : String → List String → Nat)
    (req : QueryReq) : ExecState :=
  match wrappers with
  | [] => rustBaseExecutor rowCount req
  | _ => djangoCompose wrappers (rustBaseExecutor rowCount) req

def appendSqlComment (comment : String) (sql : String) : String :=
  sql ++ " /* " ++ comment ++ " */"

def prependSqlComment (comment : String) (sql : String) : String :=
  "/* " ++ comment ++ " */ " ++ sql

end Stochelo.Wave17ExecuteWrappers
