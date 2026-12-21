import Stochelo.Semantics
import Stochelo.WindowsCascade

namespace Stochelo

/-!
# PR #2 Formal Semantics: RelatedManager Sticky/Deferred Filters, Joined Delete,
and Signal-Bearing Cascade Deletion

Executable specifications for:
- `_sticky_filter` / `filter_is_sticky` join-reuse state machine and `_defer_next_filter` flushing
- Joined `DELETE` via `WHERE pk IN (SELECT pk FROM ...)` equivalence under join multiplicity
- Signal-bearing cascade deletion fast-leaf exclusion and `pre_delete` / SQL / `post_delete` ordering
-/

/-! ### 1. Sticky and Deferred Filter State Machine -/

/-- A join edge requested by a filter predicate. -/
structure FilterJoinReq where
  alias : String
  isMultiValued : Bool
  deriving DecidableEq, Repr

/-- A single filter operation (negated flag plus its requested join edges). -/
structure FilterStep where
  negate : Bool
  joins : List FilterJoinReq
  deriving DecidableEq, Repr

/-- Join-reuse state mirrored between Django's `sql.Query` and Stochelo's native `QuerySet`. -/
structure StickyJoinState where
  usedMvAliases : List String
  filterIsSticky : Bool
  stickyNext : Bool
  deferred : Option FilterStep
  deriving DecidableEq, Repr

/-- Extract multi-valued alias keys from a filter step. -/
def stepMvAliases (step : FilterStep) : List String :=
  (step.joins.filter (·.isMultiValued)).map (·.alias)

/-- Does a filter step touch any multi-valued join? -/
def stepHasMvJoin (step : FilterStep) : Bool :=
  step.joins.any (·.isMultiValued)

/-- Django's `Query.chain()` + `QuerySet._chain()` transition on join-reuse state. -/
def chainStickyState (st : StickyJoinState) : StickyJoinState :=
  let nextUsed := if st.filterIsSticky then st.usedMvAliases else []
  let nextFilterSticky := st.stickyNext
  { usedMvAliases := nextUsed
    filterIsSticky := nextFilterSticky
    stickyNext := false
    deferred := none }

/-- Whether Django reuses an existing join alias `req` given currently reusable MV aliases. -/
def djangoReusesJoin (reusableMv : List String) (req : FilterJoinReq) : Bool :=
  if req.isMultiValued then reusableMv.contains req.alias else true

/-- Apply a filter step in-place to `StickyJoinState` (adding any new MV aliases). -/
def applyStepInplace (st : StickyJoinState) (step : FilterStep) : StickyJoinState :=
  { st with usedMvAliases := st.usedMvAliases ++ stepMvAliases step }

/-- Flush any pending deferred filter in-place (matching Django's `QuerySet.query` property). -/
def flushDeferred (st : StickyJoinState) : StickyJoinState :=
  match st.deferred with
  | none => st
  | some step => applyStepInplace { st with deferred := none } step

/-- Complete `_filter_or_exclude` transition with optional `_defer_next_filter`. -/
def filterOrExcludeState (st : StickyJoinState) (deferNext : Bool) (step : FilterStep) :
    StickyJoinState :=
  let flushed := flushDeferred st
  let chained := chainStickyState flushed
  if deferNext then
    { chained with deferred := some step }
  else
    applyStepInplace chained step

/-- Stochelo's native eligibility guard when applying `step` on state `st` (already chained). -/
def canApplyStickyNative (st : StickyJoinState) (step : FilterStep) : Bool :=
  st.usedMvAliases.isEmpty || !stepHasMvJoin step

/-! ### 2. Joined DELETE via PK-Selection Subquery -/

/-- Direct relational delete: retain every base row whose PK fails `matchesJoin`. -/
def evalDirectJoinedDelete {α : Type} (rows : List (RowId × α)) (matchesJoin : RowId → Bool) :
    List (RowId × α) :=
  rows.filter (fun r => !(matchesJoin r.1))

/-- Subquery PK-selection delete (`DELETE FROM tbl WHERE pk IN (SELECT pk FROM ...)`).
`selectedPks` may contain arbitrary duplicate PKs from multi-valued joins. -/
def evalSubqueryPkDelete {α : Type} (rows : List (RowId × α)) (selectedPks : List RowId) :
    List (RowId × α) :=
  rows.filter (fun r => !(selectedPks.contains r.1))

/-- Count of deleted rows for a direct joined delete. -/
def countDirectDeleted {α : Type} (rows : List (RowId × α)) (matchesJoin : RowId → Bool) : Nat :=
  rows.length - (evalDirectJoinedDelete rows matchesJoin).length

/-- Count of deleted rows for a PK-subquery delete. -/
def countSubqueryDeleted {α : Type} (rows : List (RowId × α)) (selectedPks : List RowId) : Nat :=
  rows.length - (evalSubqueryPkDelete rows selectedPks).length

/-! ### 3. Signal-Bearing Cascade Delete Ordering Model -/

abbrev ModelId := Nat

/-- Static + dynamic delete eligibility metadata for a model in a cascade graph. -/
structure CascadeModelCfg where
  modelId : ModelId
  isRoot : Bool
  hasOutgoing : Bool
  isRestrictTarget : Bool
  inCycle : Bool
  autoCreated : Bool
  hasPreListener : Bool
  hasPostListener : Bool
  deriving DecidableEq, Repr

/-- Whether a model actually dispatches `pre_delete` or `post_delete` signals in Django. -/
def modelEmitsSignals (cfg : CascadeModelCfg) : Bool :=
  !cfg.autoCreated && (cfg.hasPreListener || cfg.hasPostListener)

/-- Static fast-leaf predicate (independent of dynamic signal receivers). -/
def isStaticFastLeaf (cfg : CascadeModelCfg) : Bool :=
  !cfg.isRoot && !cfg.hasOutgoing && !cfg.isRestrictTarget && !cfg.inCycle

/-- Effective fast-leaf predicate: disables fast-delete whenever delete signals exist. -/
def isEffectiveFastLeaf (cfg : CascadeModelCfg) : Bool :=
  isStaticFastLeaf cfg && !modelEmitsSignals cfg

/-- Observable events emitted inside `transaction.atomic` during cascade delete. -/
inductive DeleteEvent where
  | preDelete (m : ModelId) (pk : RowId)
  | sqlFastDelete (m : ModelId)
  | sqlFieldUpdate (m : ModelId)
  | sqlDelete (m : ModelId)
  | postDelete (m : ModelId) (pk : RowId)
  deriving DecidableEq, Repr

/-- A collected model batch ready for deletion (with PKs sorted ascending). -/
structure CollectedModelBatch where
  modelId : ModelId
  ascPks : List RowId
  emitsPre : Bool
  emitsPost : Bool
  deriving DecidableEq, Repr

/-- Phase 0: `pre_delete` events in topological model order, ascending PK order. -/
def emitPreDeletePhase (batches : List CollectedModelBatch) : List DeleteEvent :=
  batches.flatMap (fun b =>
    if b.emitsPre then b.ascPks.map (DeleteEvent.preDelete b.modelId) else [])

/-- Phase 1: fast-delete SQL events for non-signal leaves. -/
def emitFastDeletePhase (fastLeaves : List ModelId) : List DeleteEvent :=
  fastLeaves.map DeleteEvent.sqlFastDelete

/-- Phase 2: `SET_NULL` / `SET_DEFAULT` / cycle-break `UPDATE` SQL events. -/
def emitFieldUpdatePhase (updates : List ModelId) : List DeleteEvent :=
  updates.map DeleteEvent.sqlFieldUpdate

/-- Phase 3: per-model SQL `DELETE` immediately followed by `post_delete` in descending PK order. -/
def emitDeleteAndPostPhase (batches : List CollectedModelBatch) : List DeleteEvent :=
  batches.flatMap (fun b =>
    let delEv := [DeleteEvent.sqlDelete b.modelId]
    let postEvs :=
      if b.emitsPost then b.ascPks.reverse.map (DeleteEvent.postDelete b.modelId) else []
    delEv ++ postEvs)

/-- Complete event trace for Stochelo's signal-bearing cascade delete. -/
def buildCascadeTrace
    (batches : List CollectedModelBatch)
    (fastLeaves : List ModelId)
    (updates : List ModelId) : List DeleteEvent :=
  emitPreDeletePhase batches ++
    emitFastDeletePhase fastLeaves ++
    emitFieldUpdatePhase updates ++
    emitDeleteAndPostPhase batches

/-- Predicate classifying whether an event is a `preDelete`. -/
def DeleteEvent.isPreDelete : DeleteEvent → Bool
  | .preDelete _ _ => true
  | _ => false

/-- Extract all PKs emitted in `preDelete` events for model `m`. -/
def extractPrePks (m : ModelId) (evs : List DeleteEvent) : List RowId :=
  evs.filterMap (fun e =>
    match e with
    | .preDelete m' pk => if m' == m then some pk else none
    | _ => none)

/-- Extract all PKs emitted in `postDelete` events for model `m`. -/
def extractPostPks (m : ModelId) (evs : List DeleteEvent) : List RowId :=
  evs.filterMap (fun e =>
    match e with
    | .postDelete m' pk => if m' == m then some pk else none
    | _ => none)

/-- `EventPrecedes a b trace` means `a` occurs strictly before `b` in `trace` (some split puts `a`
in the prefix and `b` in the suffix). -/
def EventPrecedes (a b : DeleteEvent) (trace : List DeleteEvent) : Prop :=
  ∃ pfx mid sfx, trace = pfx ++ [a] ++ mid ++ [b] ++ sfx

end Stochelo
