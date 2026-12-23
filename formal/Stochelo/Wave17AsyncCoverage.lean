namespace Stochelo.Wave17AsyncCoverage

/-!
# Wave 17 Branch 2 Specifications: Async Coverage Expansion on tokio-postgres

Formal specifications inside `namespace Stochelo.Wave17AsyncCoverage`:
1. Async `only()` / `defer()` column projection (base model and `select_related` targets):
   primary key retention, concrete-field subset soundness, and exact deferred-field complement.
2. Async SQL combinators (`union`, `union_all`, `intersection`, `difference`):
   row membership equivalence, `acount`, `aexists`, and distinct deduplication invariants.
3. Async concrete linear Multi-Table Inheritance (MTI) and proxy-over-MTI:
   parent-join column completeness, valid join-key resolution, and column count conservation.
4. Concurrent `asyncio.gather` independent `prefetch_related` attachment commutativity
   for any completion permutation over disjoint cache slots (`fields_cache`,
   `_prefetched_objects_cache`, `to_attr`), plus sound fallback isolation.
-/

/-! ### Part 1: Async only() / defer() Column Projection -/

abbrev FieldName := String

structure ModelSchema where
  pk : FieldName
  concreteFields : List FieldName
  deriving DecidableEq, Repr

inductive DeferredSpec where
  | only (wanted : List FieldName)
  | defer (omitted : List FieldName)
  deriving DecidableEq, Repr

def projectFields (schema : ModelSchema) (spec : DeferredSpec) : List FieldName :=
  match spec with
  | .only wanted =>
    schema.concreteFields.filter (fun f => f == schema.pk || wanted.contains f)
  | .defer omitted =>
    schema.concreteFields.filter (fun f => f == schema.pk || !omitted.contains f)

def deferredFields (schema : ModelSchema) (projected : List FieldName) : List FieldName :=
  schema.concreteFields.filter (fun f => !projected.contains f)

structure SelectRelatedTarget where
  schema : ModelSchema
  spec : DeferredSpec
  deriving DecidableEq, Repr

def allTargetsRetainPk (targets : List SelectRelatedTarget) : Prop :=
  ∀ t ∈ targets, t.schema.pk ∈ projectFields t.schema t.spec

/-! ### Part 2: Async Combinators (union, union_all, intersection, difference) -/

inductive CombinatorOp where
  | union
  | unionAll
  | intersection
  | difference
  deriving DecidableEq, Repr

def dedupRows {Row : Type} [DecidableEq Row] : List Row → List Row
  | [] => []
  | r :: rs =>
    let tail := dedupRows rs
    if r ∈ tail then tail else r :: tail

def evalCombinator {Row : Type} [DecidableEq Row]
    (op : CombinatorOp) (lhs rhs : List Row) : List Row :=
  match op with
  | .unionAll => lhs ++ rhs
  | .union => dedupRows (lhs ++ rhs)
  | .intersection => dedupRows (lhs.filter (fun r => rhs.contains r))
  | .difference => dedupRows (lhs.filter (fun r => !rhs.contains r))

def asyncCombinatorCount {Row : Type} [DecidableEq Row]
    (op : CombinatorOp) (lhs rhs : List Row) : Nat :=
  (evalCombinator op lhs rhs).length

def asyncCombinatorExists {Row : Type} [DecidableEq Row]
    (op : CombinatorOp) (lhs rhs : List Row) : Bool :=
  !(evalCombinator op lhs rhs).isEmpty

/-! ### Part 3: Concrete Linear MTI and Proxy-over-MTI Column Completeness -/

structure MtiColRef where
  joinKey : Option Nat
  column : String
  deriving DecidableEq, Repr

structure MtiTable where
  tableName : String
  localCols : List String
  deriving DecidableEq, Repr

structure MtiChain where
  child : MtiTable
  parents : List MtiTable
  deriving DecidableEq, Repr

def parentColRefsAux (depth : Nat) : List MtiTable → List MtiColRef
  | [] => []
  | p :: ps =>
    p.localCols.map (fun c => ⟨some depth, c⟩) ++ parentColRefsAux (depth + 1) ps

def mtiProjectedCols (chain : MtiChain) : List MtiColRef :=
  chain.child.localCols.map (fun c => ⟨none, c⟩) ++ parentColRefsAux 0 chain.parents

def validMtiJoinKey (chain : MtiChain) (jk : Option Nat) : Prop :=
  match jk with
  | none => True
  | some d => d < chain.parents.length

def proxyOverMti (chain : MtiChain) (_proxyModelName : String) : MtiChain :=
  chain

/-! ### Part 4: Concurrent Async Prefetch Attachment Commutativity and Sound Fallback -/

inductive CacheSpace where
  | fieldsCache
  | prefetchedCache
  | toAttr
  deriving DecidableEq, Repr

structure CacheSlot where
  space : CacheSpace
  key : String
  deriving DecidableEq, Repr

structure PrefetchAttachment (Val : Type) where
  slot : CacheSlot
  value : Val
  deriving DecidableEq, Repr

abbrev ObjCacheState (Val : Type) := CacheSlot → Option Val

def applyAttachment {Val : Type}
    (att : PrefetchAttachment Val) (st : ObjCacheState Val) : ObjCacheState Val :=
  fun s => if s == att.slot then some att.value else st s

def applyWave {Val : Type}
    (atts : List (PrefetchAttachment Val)) (st : ObjCacheState Val) : ObjCacheState Val :=
  atts.foldl (fun acc a => applyAttachment a acc) st

def SlotsDisjoint {Val : Type} (atts : List (PrefetchAttachment Val)) : Prop :=
  (atts.map (fun a => a.slot)).Nodup

inductive AsyncPrefetchRoute where
  | nativeAsyncCompleted
  | djangoAsyncFallback
  deriving DecidableEq, Repr

structure PrefetchFallbackResult (Val : Type) where
  route : AsyncPrefetchRoute
  callerVisibleState : ObjCacheState Val
  leakedPartialCache : Bool

def executeAsyncPrefetchTransaction {Val : Type}
    (initialCallerState : ObjCacheState Val)
    (waveAttachments : List (PrefetchAttachment Val))
    (allWavesSupported : Bool) : PrefetchFallbackResult Val :=
  if allWavesSupported then
    { route := .nativeAsyncCompleted
      callerVisibleState := applyWave waveAttachments initialCallerState
      leakedPartialCache := false }
  else
    { route := .djangoAsyncFallback
      callerVisibleState := initialCallerState
      leakedPartialCache := false }

end Stochelo.Wave17AsyncCoverage
