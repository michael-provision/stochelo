import Stochelo.PgDbapiTypedPrepare

namespace Stochelo.Recovery

open Stochelo

/-!
# Query Recovery & Clean Fallback Formal Semantics (`Recovery.lean`)

Executable specifications for:
1. Clean unmodified Django `sql.Query` recovery predicate, empty-plan compilation
   equivalence, and original `QuerySet` immutability on clone.
2. Recursive unrestricted (no-arg) `select_related()` traversal over non-nullable
   forward FKs bounded by `maxDepth`, preserving parent-before-child topological
   order, join-key uniqueness, and equivalence to Django's `get_related_selections`.
3. PostgreSQL direct-wire parameter OID resolution, 1D integer array widening,
   and transaction-safe untyped `prepare` retry on `42883` / `42804`.
-/

/-! ### 1. Clean `sql.Query` Recovery & Clone Immutability -/

inductive AliasState where
  | empty
  | baseOnly (table : String) (refcount : Nat)
  | joined
  deriving DecidableEq, Repr

structure DjangoQueryState where
  modelTable : String
  hasWhere : Bool
  whereNegated : Bool
  hasAnnotations : Bool
  hasFilteredRelations : Bool
  aliasState : AliasState
  hasExtra : Bool
  selectRelatedActive : Bool
  hasDeferred : Bool
  lowMark : Nat
  highMark : Option Nat
  distinct : Bool
  hasDistinctFields : Bool
  hasCombinator : Bool
  hasOrderBy : Bool
  defaultOrdering : Bool
  standardOrdering : Bool
  defaultCols : Bool
  hasGroupBy : Bool
  selectForUpdate : Bool
  hasValuesSelect : Bool
  hasExplicitSelect : Bool
  isEmptySet : Bool
  hasExplain : Bool
  filterSticky : Bool
  hasCustomAttr : Bool
  deriving DecidableEq, Repr

def initDjangoQuery (table : String) : DjangoQueryState :=
  { modelTable := table
    hasWhere := false
    whereNegated := false
    hasAnnotations := false
    hasFilteredRelations := false
    aliasState := .empty
    hasExtra := false
    selectRelatedActive := false
    hasDeferred := false
    lowMark := 0
    highMark := none
    distinct := false
    hasDistinctFields := false
    hasCombinator := false
    hasOrderBy := false
    defaultOrdering := true
    standardOrdering := true
    defaultCols := true
    hasGroupBy := false
    selectForUpdate := false
    hasValuesSelect := false
    hasExplicitSelect := false
    isEmptySet := false
    hasExplain := false
    filterSticky := false
    hasCustomAttr := false }

def withInitialAlias (q : DjangoQueryState) : DjangoQueryState :=
  match q.aliasState with
  | .empty => { q with aliasState := .baseOnly q.modelTable 1 }
  | _ => q

def isCleanAliasState (table : String) : AliasState → Bool
  | .empty => true
  | .baseOnly t rc => t == table && rc == 1
  | .joined => false

def isCleanDjangoQuery (q : DjangoQueryState) (expectedTable : String) : Bool :=
  q.modelTable == expectedTable &&
  !q.hasWhere &&
  !q.whereNegated &&
  !q.hasAnnotations &&
  !q.hasFilteredRelations &&
  isCleanAliasState expectedTable q.aliasState &&
  !q.hasExtra &&
  !q.selectRelatedActive &&
  !q.hasDeferred &&
  q.lowMark == 0 &&
  q.highMark.isNone &&
  !q.distinct &&
  !q.hasDistinctFields &&
  !q.hasCombinator &&
  !q.hasOrderBy &&
  q.defaultOrdering &&
  q.standardOrdering &&
  q.defaultCols &&
  !q.hasGroupBy &&
  !q.selectForUpdate &&
  !q.hasValuesSelect &&
  !q.hasExplicitSelect &&
  !q.isEmptySet &&
  !q.hasExplain &&
  !q.filterSticky &&
  !q.hasCustomAttr

inductive CompiledPlanKind where
  | bareTableScan (table : String)
  | customSql (q : DjangoQueryState)
  deriving DecidableEq, Repr

def compileNativeEmpty (table : String) : CompiledPlanKind :=
  .bareTableScan table

def compileDjangoQuery (q : DjangoQueryState) : CompiledPlanKind :=
  if isCleanDjangoQuery q q.modelTable then
    .bareTableScan q.modelTable
  else
    .customSql q

structure QuerySetState where
  modelTable : String
  nativePlan : Option String
  djangoQuery : Option DjangoQueryState
  fieldsSet : Bool
  standardIterable : Bool
  hasPrefetch : Bool
  stickyFilter : Bool
  deriving DecidableEq, Repr

def canRecoverQuerySet (qs : QuerySetState) : Bool :=
  qs.nativePlan.isNone &&
  !qs.fieldsSet &&
  qs.standardIterable &&
  !qs.hasPrefetch &&
  !qs.stickyFilter &&
  match qs.djangoQuery with
  | some q => isCleanDjangoQuery q qs.modelTable
  | none => false

/-- Clone a `QuerySetState`, returning `(originalAfter, clone)`.
Original `qs` is never mutated. -/
def cloneWithRecovery (qs : QuerySetState) : QuerySetState × QuerySetState :=
  if canRecoverQuerySet qs then
    (qs, { qs with nativePlan := some qs.modelTable, djangoQuery := none })
  else
    (qs, qs)

/-! ### 2. Recursive Unrestricted `select_related()` Traversal -/

structure FkEdgeSpec where
  fkName : String
  targetModel : String
  nullable : Bool
  isParentLink : Bool
  deriving DecidableEq, Repr

abbrev ModelGraph := String → List FkEdgeSpec

structure EmittedJoin where
  joinKey : String
  parentJoinKey : Option String
  targetModel : String
  depth : Nat
  deriving DecidableEq, Repr

def makeJoinKey (prefixKey : Option String) (fkName : String) : String :=
  match prefixKey with
  | none => fkName
  | some p => p ++ "__" ++ fkName

def eligibleUnrestrictedFk (fk : FkEdgeSpec) : Bool :=
  !fk.nullable && !fk.isParentLink

/-- Fuel-bounded DFS pre-order traversal matching Django 6.0.11
`SQLCompiler.get_related_selections(cur_depth, restricted=False)` with
`cur_depth` starting at 1 and stopping when `cur_depth > maxDepth`.
Here `remaining = maxDepth + 1 - cur_depth` decreases strictly at each hop. -/
def collectUnrestrictedSRAux
    (graph : ModelGraph)
    (curModel : String)
    (prefixKey : Option String)
    (curDepth : Nat) : Nat → List EmittedJoin
  | 0 => []
  | remaining + 1 =>
    (graph curModel).flatMap fun fk =>
      if eligibleUnrestrictedFk fk then
        let jk := makeJoinKey prefixKey fk.fkName
        let edge : EmittedJoin :=
          { joinKey := jk
            parentJoinKey := prefixKey
            targetModel := fk.targetModel
            depth := curDepth }
        edge :: collectUnrestrictedSRAux graph fk.targetModel (some jk) (curDepth + 1) remaining
      else
        []

def collectUnrestrictedSR (graph : ModelGraph) (rootModel : String) (maxDepth : Nat) :
    List EmittedJoin :=
  collectUnrestrictedSRAux graph rootModel none 1 maxDepth

/-- Direct tree model of Django 6.0.11 `SQLCompiler.get_related_selections`
with `restricted = false`. -/
inductive DjangoRelTree where
  | node (edge : EmittedJoin) (children : List DjangoRelTree)
  deriving Repr

def buildDjangoRelTreeAux
    (graph : ModelGraph)
    (curModel : String)
    (prefixKey : Option String)
    (curDepth : Nat) : Nat → List DjangoRelTree
  | 0 => []
  | remaining + 1 =>
    (graph curModel).flatMap fun fk =>
      if eligibleUnrestrictedFk fk then
        let jk := makeJoinKey prefixKey fk.fkName
        let edge : EmittedJoin :=
          { joinKey := jk
            parentJoinKey := prefixKey
            targetModel := fk.targetModel
            depth := curDepth }
        [.node edge (buildDjangoRelTreeAux graph fk.targetModel (some jk) (curDepth + 1) remaining)]
      else
        []

def flattenRelTree : DjangoRelTree → List EmittedJoin
  | .node e children => e :: children.flatMap flattenRelTree

def flattenRelForest (forest : List DjangoRelTree) : List EmittedJoin :=
  forest.flatMap flattenRelTree

def djangoGetRelatedSelections (graph : ModelGraph) (rootModel : String) (maxDepth : Nat) :
    List EmittedJoin :=
  flattenRelForest (buildDjangoRelTreeAux graph rootModel none 1 maxDepth)

/-- Every emitted edge whose `parentJoinKey = some p` has `p` in `seen` (i.e. strictly earlier). -/
def parentsPreceding (seen : List String) : List EmittedJoin → Prop
  | [] => True
  | e :: rest =>
    (match e.parentJoinKey with
     | none => True
     | some p => p ∈ seen) ∧
    parentsPreceding (e.joinKey :: seen) rest

/-! ### 3. PostgreSQL Direct-Wire Parameter OID Inference & Transaction-Safe Retry -/

inductive WireParamSpec where
  | null
  | bool
  | int (n : Int)
  | str
  | uuid
  | jsonb
  | array (elems : List WireParamSpec)
  deriving Repr

def fitsInt32 (n : Int) : Bool :=
  decide (-2147483648 ≤ n ∧ n ≤ 2147483647)

def arrayNeedsInt8Oid : List WireParamSpec → Bool → Bool → Bool
  | [], hasInt, needsInt8 => hasInt && needsInt8
  | .null :: rest, hasInt, needsInt8 => arrayNeedsInt8Oid rest hasInt needsInt8
  | .int n :: rest, _, needsInt8 =>
    arrayNeedsInt8Oid rest true (needsInt8 || !fitsInt32 n)
  | _ :: _, _, _ => false

/-- Exact mirror of `infer_wire_param_oid` in `src/wire_exec.rs`. -/
def inferWireParamOid : WireParamSpec → Nat
  | .null => oidUnspecified
  | .str => oidUnspecified
  | .bool => oidBool
  | .int n => inferPgIntOid n
  | .uuid => oidUuid
  | .jsonb => oidJsonb
  | .array elems =>
    if arrayNeedsInt8Oid elems false false then oidInt8Array else oidUnspecified

def isPrepareTypeMismatchCode (sqlstate : String) : Bool :=
  sqlstate == "42883" || sqlstate == "42804"

/-- Exact mirror of the transaction-safe untyped `prepare` retry guard in
`PgSessionCore::prepare_and_cache`. -/
def shouldRetryUntypedPrepare
    (allowUntypedRetry : Bool)
    (inTx : Bool)
    (hasExplicitHints : Bool)
    (sqlstate : String) : Bool :=
  allowUntypedRetry && !inTx && hasExplicitHints && isPrepareTypeMismatchCode sqlstate

inductive PrepareOutcome where
  | typedOk (oid : Nat)
  | untypedOk (schemaOid : Nat)
  | err (sqlstate : String)
  deriving DecidableEq, Repr

def resolvePreparedOid
    (hintOid schemaOid : Nat)
    (typedSucceeds : Bool)
    (sqlstate : String)
    (allowUntypedRetry inTx : Bool) : PrepareOutcome :=
  if typedSucceeds then
    .typedOk hintOid
  else if shouldRetryUntypedPrepare allowUntypedRetry inTx (hintOid != oidUnspecified) sqlstate then
    .untypedOk schemaOid
  else
    .err sqlstate

end Stochelo.Recovery
