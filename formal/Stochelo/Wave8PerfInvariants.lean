import Stochelo.Semantics
import Stochelo.WireRichTypes
import Stochelo.NestedJsonRichWritesCache

namespace Stochelo

/-!
# Wave 8 Hot-Path Performance & Debug-Cursor Alias Invariants (`Wave8PerfInvariants.lean`)

Executable specifications for PR 27:
1. QuerySet clone isolation (shallow dict copy + immutable plan sharing + custom subclass
   extra attribute preservation + sticky filter state transition).
2. Per-schema `select_related` wire metadata cache keying soundness across base and joined
   models (TZ-sensitive graphs require TZ key equality; TZ-free graphs are TZ-invariant).
3. Debug-cursor `SELECT col AS alias` projection rewriting (exact row-tuple and row-order
   invariance, plus strict no-op behavior when debug cursor and query logging are off).
4. Lock-free telemetry counter conservation when telemetry hooks and suppression are inactive.
-/

/-! ### 1. QuerySet Clone Isolation -/

abbrev QsId := Nat

structure QsState where
  plan : List String
  ops : List String
  joins : List (String × String)
  annotations : List (String × String)
  extraAttrs : List (String × String)
  resultCache : Option (List Nat)
  stickyFilter : Bool
  nativeSticky : Bool
  deriving DecidableEq, Repr

structure QsHeap where
  nextId : QsId
  entries : List (QsId × QsState)
  deriving DecidableEq, Repr

def QsHeap.lookup (h : QsHeap) (id : QsId) : Option QsState :=
  (h.entries.find? (fun p => p.1 == id)).map Prod.snd

def QsHeap.valid (h : QsHeap) : Prop :=
  ∀ p ∈ h.entries, p.1 < h.nextId

def cloneQsState
    (parent : QsState)
    (nextPlan : List String)
    (nextOps : List String)
    (forClone : Bool) : QsState :=
  { plan := nextPlan
    ops := nextOps
    joins := parent.joins
    annotations := parent.annotations
    extraAttrs := parent.extraAttrs
    resultCache := none
    stickyFilter := if forClone then parent.stickyFilter else false
    nativeSticky := if !forClone && parent.stickyFilter then true else false }

def QsHeap.cloneFrom
    (h : QsHeap)
    (parentId : QsId)
    (nextPlan : List String)
    (nextOps : List String)
    (forClone : Bool) : Option (QsId × QsHeap) :=
  match h.lookup parentId with
  | none => none
  | some parent =>
    let childId := h.nextId
    let childState := cloneQsState parent nextPlan nextOps forClone
    some (childId, { nextId := childId + 1, entries := (childId, childState) :: h.entries })

def QsHeap.update (h : QsHeap) (targetId : QsId) (f : QsState → QsState) : QsHeap :=
  { h with entries := h.entries.map (fun p => if p.1 == targetId then (p.1, f p.2) else p) }

inductive QsMutation where
  | addFilter (clause : String)
  | addJoin (key : String) (table : String)
  | addAnnotation (alias : String) (expr : String)
  | setExtraAttr (k : String) (v : String)
  | setResultCache (rows : List Nat)
  deriving DecidableEq, Repr

def applyQsMutation (m : QsMutation) (s : QsState) : QsState :=
  match m with
  | .addFilter clause => { s with plan := s.plan ++ [clause], ops := s.ops ++ [clause] }
  | .addJoin key table => { s with joins := (key, table) :: s.joins }
  | .addAnnotation alias expr => { s with annotations := (alias, expr) :: s.annotations }
  | .setExtraAttr k v => { s with extraAttrs := (k, v) :: s.extraAttrs }
  | .setResultCache rows => { s with resultCache := some rows }

/-! ### 2. `select_related` Wire Metadata Cache Keying Soundness -/

structure SelectRelatedGraph where
  baseFields : List WireFieldKind
  relFields : List (List WireFieldKind)
  deriving DecidableEq, Repr

def graphHasTzSensitiveField (g : SelectRelatedGraph) : Bool :=
  modelHasTzSensitiveField g.baseFields || g.relFields.any modelHasTzSensitiveField

def computeSelectRelatedWireMeta
    (d : WireDialect) (tz : WireTzState) (g : SelectRelatedGraph) :
    Option (List WireCoercionTag × List (List WireCoercionTag)) :=
  match computeModelWireMeta d tz g.baseFields with
  | none => none
  | some baseTags =>
    match g.relFields.mapM (computeModelWireMeta d tz) with
    | none => none
    | some relTags => some (baseTags, relTags)

structure SrWireCacheKey where
  relSig : List String
  alias : String
  dialect : WireDialect
  opsTag : Nat
  tzKey : Option WireModelCacheKey
  deriving DecidableEq, Repr

def makeSrWireCacheKey
    (relSig : List String)
    (alias : String)
    (d : WireDialect)
    (opsTag : Nat)
    (tz : WireTzState)
    (hasTzField : Bool) : SrWireCacheKey :=
  { relSig := relSig
    alias := alias
    dialect := d
    opsTag := opsTag
    tzKey := if hasTzField then some (wireCacheKeyOf d tz) else none }

structure SrWireCacheEntry where
  key : SrWireCacheKey
  val : Option (List WireCoercionTag × List (List WireCoercionTag))
  deriving DecidableEq, Repr

def lookupSrWireCache
    (cache : List SrWireCacheEntry) (k : SrWireCacheKey) :
    Option (Option (List WireCoercionTag × List (List WireCoercionTag))) :=
  (cache.find? (fun e => e.key == k)).map (fun e => e.val)

def getOrComputeSrWireMeta
    (cache : List SrWireCacheEntry)
    (relSig : List String)
    (alias : String)
    (d : WireDialect)
    (opsTag : Nat)
    (tz : WireTzState)
    (g : SelectRelatedGraph) :
    Option (List WireCoercionTag × List (List WireCoercionTag)) × List SrWireCacheEntry :=
  let key := makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g)
  match lookupSrWireCache cache key with
  | some cached => (cached, cache)
  | none =>
    let computed := computeSelectRelatedWireMeta d tz g
    (computed, { key := key, val := computed } :: cache)

def SrWireCacheSound (g : SelectRelatedGraph) (cache : List SrWireCacheEntry) : Prop :=
  ∀ e ∈ cache,
    ∀ relSig alias d opsTag tz,
      e.key = makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g) →
      e.val = computeSelectRelatedWireMeta d tz g

/-! ### 3. Debug-Cursor `SELECT col AS alias` Projection Invariance -/

inductive DebugProjItem where
  | col (colRef : String)
  | aliasedCol (colRef : String) (alias : String)
  | computed (alias : String) (valOf : Row → Val)

def evalDebugProjItem (row : Row) : DebugProjItem → Val
  | .col ref => row ref
  | .aliasedCol ref _ => row ref
  | .computed _ f => f row

def evalDebugProjTuple (items : List DebugProjItem) (row : Row) : List Val :=
  items.map (evalDebugProjItem row)

def evalDebugProjRows (items : List DebugProjItem) (rows : List Row) : List (List Val) :=
  rows.map (evalDebugProjTuple items)

def rewriteJoinedColAliases :
    List (Option String) → List DebugProjItem → List DebugProjItem
  | [], items => items
  | _, [] => []
  | some alias :: restA, .col ref :: restI =>
    .aliasedCol ref alias :: rewriteJoinedColAliases restA restI
  | none :: restA, item :: restI =>
    item :: rewriteJoinedColAliases restA restI
  | some _ :: restA, item :: restI =>
    item :: rewriteJoinedColAliases restA restI

def applyDebugAliases
    (debugCursor queriesLogged : Bool)
    (aliases : List (Option String))
    (items : List DebugProjItem) : List DebugProjItem :=
  if debugCursor || queriesLogged then
    rewriteJoinedColAliases aliases items
  else
    items

def projItemAlias : DebugProjItem → Option String
  | .col _ => none
  | .aliasedCol _ alias => some alias
  | .computed alias _ => some alias

/-! ### 4. Lock-Free Telemetry Counter Conservation -/

structure TelemetryCounts where
  nativeExecs : Nat
  emptyShortCircuits : Nat
  deriving DecidableEq, Repr

def stepLockedTelemetry (st : TelemetryCounts) (emptyShortCircuit : Bool) : TelemetryCounts :=
  { nativeExecs := st.nativeExecs + 1
    emptyShortCircuits := if emptyShortCircuit then st.emptyShortCircuits + 1 else st.emptyShortCircuits }

def runLockedTelemetry (events : List Bool) : TelemetryCounts :=
  events.foldl stepLockedTelemetry { nativeExecs := 0, emptyShortCircuits := 0 }

def runLockFreeTelemetry (events : List Bool) : TelemetryCounts :=
  { nativeExecs := events.length
    emptyShortCircuits := events.count true }

end Stochelo
