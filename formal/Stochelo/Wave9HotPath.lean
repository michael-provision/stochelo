import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 9 Hot-Path Filter, Join Cache, Direct-Wire Writes & FileField Invariants (`Wave9HotPath.lean`)

Executable specifications for PR 28:
1. Fast-path local filter builder equivalence to the general filter builder across
   `exact`, `isnull`, `gt`/`gte`/`lt`/`lte`, `in`, multi-kwarg conjunctions,
   negated conjunctions (`exclude(a=1, b=2)`), per-schema lookup key cache soundness,
   and ForeignKey model-instance PK extraction.
2. Join-path cache soundness when no `FilteredRelation` shadows the root segment, plus
   `_FR_TLS` fast-skip soundness for empty `filtered_relations`.
3. Direct-wire write/select routing soundness: debug cursor, query logging, and execute
   wrappers always bypass direct wire; database errors propagate without retry; pre-execution
   fallbacks preserve database state; unified sessions support atomic blocks.
4. `FileField` / `ImageField` pre-save commit invariants: committing uncommitted files
   writes to storage and yields committed paths; unnamed files raise an error without
   storage mutation; already-committed files are idempotent; `update_fields` is respected.
-/

/-! ### 1. Fast-Path Filter Equivalence & Key Cache Soundness -/

inductive W9Lookup where
  | exact (v : Option Val)
  | isnull (b : Bool)
  | gt (v : Val)
  | gte (v : Val)
  | lt (v : Val)
  | lte (v : Val)
  | inList (vs : List (Option Val))
  deriving DecidableEq, Repr

structure W9Atom where
  joinKey : Option String
  col : String
  lookup : W9Lookup
  deriving DecidableEq, Repr

inductive W9FilterAst where
  | alwaysTrue
  | atom (a : W9Atom)
  | and (l r : W9FilterAst)
  | not (inner : W9FilterAst)
  deriving DecidableEq, Repr

def W9Lookup.toCanonical : W9Lookup → W9Lookup
  | .exact none => .isnull true
  | other => other

def W9Atom.canonicalize (a : W9Atom) : W9Atom :=
  { a with lookup := a.lookup.toCanonical }

def attachFilterNode (existing : W9FilterAst) (added : W9FilterAst) (negate : Bool) : W9FilterAst :=
  let node := if negate then .not added else added
  match existing with
  | .alwaysTrue => node
  | other => .and other node

def foldAtomsAnd : List W9Atom → Option W9FilterAst
  | [] => none
  | a :: rest =>
    some (rest.foldl (fun acc x => .and acc (.atom x.canonicalize)) (.atom a.canonicalize))

def generalFilterBuild (existing : W9FilterAst) (atoms : List W9Atom) (negate : Bool) : W9FilterAst :=
  match foldAtomsAnd atoms with
  | none => existing
  | some conj => attachFilterNode existing conj negate

def fastFilterSingle (existing : W9FilterAst) (a : W9Atom) (negate : Bool) : W9FilterAst :=
  attachFilterNode existing (.atom a.canonicalize) negate

def fastFilterMulti (existing : W9FilterAst) (atoms : List W9Atom) (negate : Bool) : W9FilterAst :=
  match foldAtomsAnd atoms with
  | none => existing
  | some conj => attachFilterNode existing conj negate

def evalW9Lookup (colVal : Val) : W9Lookup → TriBool
  | .exact none => TriBool.ofBool (colVal == .null)
  | .exact (some rhs) =>
    match colVal, rhs with
    | .null, _ => .u
    | _, .null => .u
    | a, b => TriBool.ofBool (a == b)
  | .isnull b => TriBool.ofBool (if b then colVal == .null else colVal != .null)
  | .gt rhs =>
    match colVal, rhs with
    | .int a, .int b => TriBool.ofBool (a > b)
    | .str a, .str b => TriBool.ofBool (a > b)
    | .null, _ => .u
    | _, .null => .u
    | _, _ => .f
  | .gte rhs =>
    match colVal, rhs with
    | .int a, .int b => TriBool.ofBool (a >= b)
    | .str a, .str b => TriBool.ofBool (a >= b)
    | .null, _ => .u
    | _, .null => .u
    | _, _ => .f
  | .lt rhs =>
    match colVal, rhs with
    | .int a, .int b => TriBool.ofBool (a < b)
    | .str a, .str b => TriBool.ofBool (a < b)
    | .null, _ => .u
    | _, .null => .u
    | _, _ => .f
  | .lte rhs =>
    match colVal, rhs with
    | .int a, .int b => TriBool.ofBool (a <= b)
    | .str a, .str b => TriBool.ofBool (a <= b)
    | .null, _ => .u
    | _, .null => .u
    | _, _ => .f
  | .inList vs =>
    let nonNulls := vs.filterMap id
    if nonNulls.isEmpty then .f
    else
      match colVal with
      | .null => .u
      | v => TriBool.ofBool (nonNulls.any (fun x => x == v))

def evalW9Ast (row : String → Val) : W9FilterAst → TriBool
  | .alwaysTrue => .t
  | .atom a => evalW9Lookup (row a.col) a.lookup
  | .and l r => TriBool.and (evalW9Ast row l) (evalW9Ast row r)
  | .not inner => TriBool.not (evalW9Ast row inner)

structure LookupKeyCacheEntry where
  rawKey : String
  col : String
  lookupName : String
  classLookupsVer : Nat
  isStandard : Bool
  deriving DecidableEq, Repr

def resolveKeyFresh
    (parseKey : String → Option (String × String))
    (checkStd : Nat → String → Bool)
    (classLookupsVer : Nat)
    (hasInstanceLookups : Bool)
    (rawKey : String) : Option (String × String × Bool) :=
  if hasInstanceLookups then none
  else
    match parseKey rawKey with
    | none => none
    | some (col, lname) => some (col, lname, checkStd classLookupsVer lname)

def lookupKeyCache
    (cache : List LookupKeyCacheEntry)
    (rawKey : String)
    (curClassLookupsVer : Nat)
    (hasInstanceLookups : Bool) : Option (String × String × Bool) :=
  if hasInstanceLookups then none
  else
    match cache.find? (fun e => e.rawKey == rawKey) with
    | none => none
    | some e =>
      if e.classLookupsVer == curClassLookupsVer then
        some (e.col, e.lookupName, e.isStandard)
      else
        none

def LookupKeyCacheSound
    (parseKey : String → Option (String × String))
    (checkStd : Nat → String → Bool)
    (cache : List LookupKeyCacheEntry) : Prop :=
  ∀ e ∈ cache,
    parseKey e.rawKey = some (e.col, e.lookupName) ∧
    e.isStandard = checkStd e.classLookupsVer e.lookupName

structure FkModelArg where
  modelTag : String
  pkVal : Option Val
  deriving DecidableEq, Repr

def extractFkModelPk (expectedModelTag : String) (arg : FkModelArg) : Option Val :=
  if arg.modelTag == expectedModelTag then arg.pkVal else none

/-! ### 2. Join-Path Cache Soundness & `_FR_TLS` Guard -/

structure W9JoinEdge where
  joinKey : String
  targetModel : String
  targetSchemaVer : Nat
  deriving DecidableEq, Repr

structure W9JoinPathEntry where
  segments : List String
  allowMv : Bool
  forSr : Bool
  edges : List W9JoinEdge
  relSnapVer : Nat
  deriving DecidableEq, Repr

def entryValid
    (curSchemaVer : String → Nat)
    (curRelVer : Nat)
    (e : W9JoinPathEntry) : Bool :=
  e.relSnapVer == curRelVer &&
  e.edges.all (fun edge => curSchemaVer edge.targetModel == edge.targetSchemaVer)

def lookupJoinPathCache
    (cache : List W9JoinPathEntry)
    (activeFr : List String)
    (curSchemaVer : String → Nat)
    (curRelVer : Nat)
    (segments : List String)
    (allowMv forSr : Bool) : Option (List W9JoinEdge) :=
  if !activeFr.isEmpty || segments.isEmpty then none
  else
    match cache.find? (fun e => e.segments == segments && e.allowMv == allowMv && e.forSr == forSr) with
    | none => none
    | some e =>
      if entryValid curSchemaVer curRelVer e then some e.edges else none

def JoinPathCacheSound
    (resolveFresh : (String → Nat) → Nat → List String → Bool → Bool → Option (List W9JoinEdge))
    (cache : List W9JoinPathEntry) : Prop :=
  ∀ e ∈ cache,
    ∀ curSchemaVer curRelVer,
      entryValid curSchemaVer curRelVer e = true →
      resolveFresh curSchemaVer curRelVer e.segments e.allowMv e.forSr = some e.edges

def getOrResolveJoinPath
    (resolveFresh : (String → Nat) → Nat → List String → Bool → Bool → Option (List W9JoinEdge))
    (cache : List W9JoinPathEntry)
    (activeFr : List String)
    (curSchemaVer : String → Nat)
    (curRelVer : Nat)
    (segments : List String)
    (allowMv forSr : Bool) : Option (List W9JoinEdge) × List W9JoinPathEntry :=
  if !activeFr.isEmpty then
    (resolveFresh curSchemaVer curRelVer segments allowMv forSr, cache)
  else
    match lookupJoinPathCache cache activeFr curSchemaVer curRelVer segments allowMv forSr with
    | some edges => (some edges, cache)
    | none =>
      let res := resolveFresh curSchemaVer curRelVer segments allowMv forSr
      match res with
      | some edges =>
        if !segments.isEmpty && !edges.isEmpty &&
           edges.all (fun edge => curSchemaVer edge.targetModel == edge.targetSchemaVer) then
          let entry : W9JoinPathEntry :=
            { segments := segments
              allowMv := allowMv
              forSr := forSr
              edges := edges
              relSnapVer := curRelVer }
          (some edges, entry :: cache)
        else
          (some edges, cache)
      | none => (none, cache)

def effectiveFrPushAlways (explicitFr : Option (List String)) (currentTls : Option (List String)) :
    Option (List String) :=
  match explicitFr with
  | some [] => none
  | some fr => some fr
  | none => currentTls

def effectiveFrOptimized (explicitFr : Option (List String)) (currentTls : Option (List String)) :
    Option (List String) :=
  let needTlsSwap :=
    match explicitFr with
    | some (_ :: _) => true
    | some [] => currentTls.isSome
    | none => false
  if needTlsSwap then
    match explicitFr with
    | some [] => none
    | some fr => some fr
    | none => currentTls
  else
    currentTls

/-! ### 3. Direct-Wire Write & Select Routing Soundness -/

structure W9WireGuard where
  directEnabled : Bool
  isUnified : Bool
  inAtomic : Bool
  autocommit : Bool
  debugCursor : Bool
  queriesLogged : Bool
  hasExecuteWrappers : Bool
  paramsSupported : Bool
  coercionsSupported : Bool
  deriving DecidableEq, Repr

def allowDirectWireWrite (g : W9WireGuard) : Bool :=
  g.directEnabled &&
  g.isUnified &&
  !g.debugCursor &&
  !g.queriesLogged &&
  !g.hasExecuteWrappers &&
  g.paramsSupported &&
  g.coercionsSupported

def allowDirectWireSelect (g : W9WireGuard) : Bool :=
  let sessionOk := g.isUnified || (!g.inAtomic && g.autocommit)
  g.directEnabled &&
  sessionOk &&
  !g.debugCursor &&
  !g.queriesLogged &&
  !g.hasExecuteWrappers &&
  g.paramsSupported &&
  g.coercionsSupported

inductive WireWriteOutcome where
  | ok (rows : List (List Val)) (dbWritten : Bool)
  | preExecFallback
  | dbError (sqlstate : String)
  deriving DecidableEq, Repr

inductive FinalWriteResult where
  | wireOk (rows : List (List Val))
  | cursorFallback (rows : List (List Val))
  | raisedError (sqlstate : String)
  deriving DecidableEq, Repr

def executeWriteWithWire
    (g : W9WireGuard)
    (wireAttempt : WireWriteOutcome)
    (cursorRows : List (List Val)) : FinalWriteResult :=
  if allowDirectWireWrite g then
    match wireAttempt with
    | .ok rows _ => .wireOk rows
    | .dbError code => .raisedError code
    | .preExecFallback => .cursorFallback cursorRows
  else
    .cursorFallback cursorRows

def totalWriteExecutions (g : W9WireGuard) (wireAttempt : WireWriteOutcome) : Nat :=
  if allowDirectWireWrite g then
    match wireAttempt with
    | .ok _ true => 1
    | .ok _ false => 0
    | .dbError _ => 1
    | .preExecFallback => 1
  else
    1

/-! ### 4. `FileField` Pre-Save Commit Invariants -/

inductive FileVal where
  | noneVal
  | strPath (path : String)
  | fieldFile (name : Option String) (hasFile : Bool) (committed : Bool)
  | rawFile (name : Option String)
  deriving DecidableEq, Repr

structure StorageState where
  savedPaths : List String
  deriving DecidableEq, Repr

inductive FilePreSaveResult where
  | ok (nextVal : FileVal) (nextStorage : StorageState)
  | missingNameError
  deriving DecidableEq, Repr

def isCommittedFileVal : FileVal → Bool
  | .noneVal => true
  | .strPath _ => true
  | .fieldFile _ _ true => true
  | .fieldFile none false false => true
  | _ => false

def preSaveFileVal (st : StorageState) (uploadPrefix : String) : FileVal → FilePreSaveResult
  | .noneVal => .ok .noneVal st
  | .strPath p => .ok (.strPath p) st
  | .fieldFile (some name) _ false =>
    let stored := uploadPrefix ++ name
    .ok (.strPath stored) { savedPaths := stored :: st.savedPaths }
  | .fieldFile none true _ => .missingNameError
  | .fieldFile name hasFile true => .ok (.fieldFile name hasFile true) st
  | .fieldFile none false false => .ok (.fieldFile none false false) st
  | .rawFile none => .missingNameError
  | .rawFile (some name) =>
    let stored := uploadPrefix ++ name
    .ok (.strPath stored) { savedPaths := stored :: st.savedPaths }

structure FieldEntry where
  name : String
  val : FileVal
  deriving DecidableEq, Repr

def commitSelectedFileFields
    (st : StorageState)
    (uploadPrefix : String)
    (targetFields : List String)
    (entries : List FieldEntry) : Option (List FieldEntry × StorageState) :=
  match entries with
  | [] => some ([], st)
  | e :: rest =>
    if targetFields.contains e.name then
      match preSaveFileVal st uploadPrefix e.val with
      | .missingNameError => none
      | .ok nextVal nextSt =>
        match commitSelectedFileFields nextSt uploadPrefix targetFields rest with
        | none => none
        | some (restOut, finalSt) => some ({ e with val := nextVal } :: restOut, finalSt)
    else
      match commitSelectedFileFields st uploadPrefix targetFields rest with
      | none => none
      | some (restOut, finalSt) => some (e :: restOut, finalSt)

end Stochelo
