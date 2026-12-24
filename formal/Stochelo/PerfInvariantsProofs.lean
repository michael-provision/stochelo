import Stochelo.PerfInvariants
import Stochelo.NestedJsonRichWritesCacheProofs

namespace Stochelo

/-!
# Hot-Path Performance Machine-Checked Proofs (`PerfInvariantsProofs.lean`)

15 machine-checked theorems covering clone isolation and debug-cursor alias invariants (complete proofs, standard axioms only):
1. `cloneQs_preserves_parent`
2. `chainMutation_on_clone_preserves_parent`
3. `cloneQs_resets_cache_and_preserves_extra_attrs`
4. `cloneQs_sticky_transition`
5. `sibling_clones_isolated`
6. `selectRelatedWireMeta_tz_invariant_when_no_tz_field`
7. `selectRelatedWireMeta_tz_key_required_when_tz_sensitive`
8. `selectRelatedWireMeta_tz_key_eq_implies_same_result`
9. `getOrComputeSrWireMeta_sound_and_preserves_invariant`
10. `emptySrWireCache_sound`
11. `aliasedCol_eval_eq_col`
12. `applyDebugAliases_preserves_row_tuple`
13. `applyDebugAliases_preserves_rows_and_order`
14. `applyDebugAliases_noop_when_production_and_emits_when_debug`
15. `lockFreeTelemetry_matches_locked_store`
-/

/-! ### Part 1: QuerySet Clone Isolation Proofs -/

private theorem find_entries_mem_lt
    (entries : List (QsId × QsState)) (k : QsId) (v : QsState) (bound : Nat)
    (hValid : ∀ p ∈ entries, p.1 < bound)
    (hFind : entries.find? (fun p => p.1 == k) = some (k, v)) :
    k < bound := by
  have hMem := List.mem_of_find?_eq_some hFind
  exact hValid (k, v) hMem

private theorem find_entries_eq_key
    (entries : List (QsId × QsState)) (k : QsId) (p : QsId × QsState)
    (hFind : entries.find? (fun q => q.1 == k) = some p) :
    p.1 = k := by
  have hPred := List.find?_some hFind
  exact beq_iff_eq.mp hPred

private theorem lookup_cons_ne
    (h : QsHeap) (newId id : QsId) (st : QsState) (hNe : newId ≠ id) :
    QsHeap.lookup { nextId := newId + 1, entries := (newId, st) :: h.entries } id =
      h.lookup id := by
  simp only [QsHeap.lookup, List.find?_cons]
  have hBeq : (newId == id) = false := beq_false_of_ne hNe
  simp [hBeq]

private theorem lookup_update_ne
    (entries : List (QsId × QsState)) (targetId id : QsId) (f : QsState → QsState)
    (hNe : targetId ≠ id) :
    (entries.map (fun p => if p.1 == targetId then (p.1, f p.2) else p)).find?
      (fun p => p.1 == id) =
    entries.find? (fun p => p.1 == id) := by
  induction entries with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.map_cons]
    by_cases hEq : hd.1 = targetId
    · have hT : (hd.1 == targetId) = true := beq_iff_eq.mpr hEq
      have hIdNe : hd.1 ≠ id := by rw [hEq]; exact hNe
      have hF : (hd.1 == id) = false := beq_false_of_ne hIdNe
      simp only [hT, ↓reduceIte, List.find?_cons, hF]
      exact ih
    · have hF : (hd.1 == targetId) = false := beq_false_of_ne hEq
      simp only [hF, Bool.false_eq_true, ↓reduceIte, List.find?_cons]
      cases (hd.1 == id)
      · exact ih
      · rfl

private theorem cloneFrom_preserves_valid
    (h h' : QsHeap) (parentId childId : QsId)
    (nextPlan nextOps : List String) (forClone : Bool)
    (hValid : h.valid)
    (hClone : h.cloneFrom parentId nextPlan nextOps forClone = some (childId, h')) :
    h'.valid ∧ childId = h.nextId := by
  unfold QsHeap.cloneFrom at hClone
  cases hLook : h.lookup parentId with
  | none => simp [hLook] at hClone
  | some parent =>
    simp only [hLook, Option.some.injEq, Prod.mk.injEq] at hClone
    rcases hClone with ⟨rfl, rfl⟩
    refine ⟨?_, rfl⟩
    intro p hp
    simp only [List.mem_cons] at hp
    rcases hp with rfl | hpTail
    · exact Nat.lt_succ_self h.nextId
    · exact Nat.lt_trans (hValid p hpTail) (Nat.lt_succ_self h.nextId)

-- Theorem 1: Cloning a parent QuerySet never modifies the parent's state in the heap.
theorem cloneQs_preserves_parent
    (h h' : QsHeap) (parentId childId : QsId) (parent : QsState)
    (nextPlan nextOps : List String) (forClone : Bool)
    (hValid : h.valid)
    (hParent : h.lookup parentId = some parent)
    (hClone : h.cloneFrom parentId nextPlan nextOps forClone = some (childId, h')) :
    h'.lookup parentId = some parent ∧ childId ≠ parentId := by
  have hParentLt : parentId < h.nextId := by
    unfold QsHeap.lookup at hParent
    cases hFind : h.entries.find? (fun p => p.1 == parentId) with
    | none => simp [hFind] at hParent
    | some found =>
      have hKey := find_entries_eq_key h.entries parentId found hFind
      have hMem := List.mem_of_find?_eq_some hFind
      have hLt := hValid found hMem
      rwa [hKey] at hLt
  unfold QsHeap.cloneFrom at hClone
  rw [hParent] at hClone
  simp only [Option.some.injEq, Prod.mk.injEq] at hClone
  rcases hClone with ⟨rfl, rfl⟩
  have hNe : h.nextId ≠ parentId := Nat.ne_of_gt hParentLt
  refine ⟨?_, hNe⟩
  rw [lookup_cons_ne h h.nextId parentId _ hNe]
  exact hParent

-- Theorem 2: Mutating a cloned QuerySet (adding filters, joins, annotations, extra attributes,
-- or caching results) never mutates the parent QuerySet's plan, ops, joins, annotations, or cache.
theorem chainMutation_on_clone_preserves_parent
    (h h' : QsHeap) (parentId childId : QsId) (parent : QsState)
    (nextPlan nextOps : List String) (forClone : Bool) (m : QsMutation)
    (hValid : h.valid)
    (hParent : h.lookup parentId = some parent)
    (hClone : h.cloneFrom parentId nextPlan nextOps forClone = some (childId, h')) :
    (h'.update childId (applyQsMutation m)).lookup parentId = some parent := by
  have ⟨hParentAfter, hNe⟩ :=
    cloneQs_preserves_parent h h' parentId childId parent nextPlan nextOps forClone hValid hParent hClone
  unfold QsHeap.lookup QsHeap.update
  rw [lookup_update_ne h'.entries childId parentId (applyQsMutation m) hNe]
  exact hParentAfter

-- Theorem 3: A freshly cloned QuerySet always clears `_result_cache` to `none` and preserves
-- custom subclass `extraAttrs` identically from its parent.
theorem cloneQs_resets_cache_and_preserves_extra_attrs
    (h h' : QsHeap) (parentId childId : QsId) (parent : QsState)
    (nextPlan nextOps : List String) (forClone : Bool)
    (hParent : h.lookup parentId = some parent)
    (hClone : h.cloneFrom parentId nextPlan nextOps forClone = some (childId, h')) :
    ∃ child,
      h'.lookup childId = some child ∧
      child.resultCache = none ∧
      child.extraAttrs = parent.extraAttrs ∧
      child.plan = nextPlan ∧
      child.ops = nextOps := by
  unfold QsHeap.cloneFrom at hClone
  rw [hParent] at hClone
  simp only [Option.some.injEq, Prod.mk.injEq] at hClone
  rcases hClone with ⟨rfl, rfl⟩
  refine ⟨cloneQsState parent nextPlan nextOps forClone, ?_, rfl, rfl, rfl, rfl⟩
  simp [QsHeap.lookup]

-- Theorem 4: Sticky filter state transitions match Django `_chain` / `_clone` semantics exactly.
theorem cloneQs_sticky_transition
    (parent : QsState) (nextPlan nextOps : List String) :
    (cloneQsState parent nextPlan nextOps true).stickyFilter = parent.stickyFilter ∧
    (cloneQsState parent nextPlan nextOps true).nativeSticky = false ∧
    (cloneQsState parent nextPlan nextOps false).stickyFilter = false ∧
    (cloneQsState parent nextPlan nextOps false).nativeSticky = parent.stickyFilter := by
  cases h : parent.stickyFilter <;> simp [cloneQsState, h]

-- Theorem 5: Two sibling clones branched from the same parent remain isolated from both the
-- parent and each other under independent mutations.
theorem sibling_clones_isolated
    (h h1 h2 : QsHeap) (parentId child1 child2 : QsId) (parent : QsState)
    (p1 o1 p2 o2 : List String) (m1 m2 : QsMutation)
    (hValid : h.valid)
    (hParent : h.lookup parentId = some parent)
    (hClone1 : h.cloneFrom parentId p1 o1 false = some (child1, h1))
    (hClone2 : h1.cloneFrom parentId p2 o2 false = some (child2, h2)) :
    let hFinal := (h2.update child1 (applyQsMutation m1)).update child2 (applyQsMutation m2)
    hFinal.lookup parentId = some parent ∧ child1 ≠ child2 := by
  have ⟨hValid1, hId1⟩ := cloneFrom_preserves_valid h h1 parentId child1 p1 o1 false hValid hClone1
  have ⟨hParent1, hNe1⟩ := cloneQs_preserves_parent h h1 parentId child1 parent p1 o1 false hValid hParent hClone1
  have ⟨_, hId2⟩ := cloneFrom_preserves_valid h1 h2 parentId child2 p2 o2 false hValid1 hClone2
  have ⟨hParent2, hNe2⟩ := cloneQs_preserves_parent h1 h2 parentId child2 parent p2 o2 false hValid1 hParent1 hClone2
  have hSibNe : child1 ≠ child2 := by
    have hNextEq : h1.nextId = h.nextId + 1 := by
      unfold QsHeap.cloneFrom at hClone1
      rw [hParent] at hClone1
      simp only [Option.some.injEq, Prod.mk.injEq] at hClone1
      rcases hClone1 with ⟨_, rfl⟩
      rfl
    rw [hId1, hId2, hNextEq]
    exact Nat.ne_of_lt (Nat.lt_succ_self h.nextId)
  refine ⟨?_, hSibNe⟩
  unfold QsHeap.lookup QsHeap.update
  rw [lookup_update_ne _ child2 parentId (applyQsMutation m2) hNe2]
  rw [lookup_update_ne _ child1 parentId (applyQsMutation m1) hNe1]
  exact hParent2

/-! ### Part 2: `select_related` Wire Metadata Cache Keying Soundness Proofs -/

private theorem relFields_tz_invariant
    (d : WireDialect) (tz1 tz2 : WireTzState) (rels : List (List WireFieldKind))
    (hNoTz : rels.any modelHasTzSensitiveField = false) :
    rels.mapM (computeModelWireMeta d tz1) = rels.mapM (computeModelWireMeta d tz2) := by
  induction rels with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.any_cons, Bool.or_eq_false_iff] at hNoTz
    rcases hNoTz with ⟨hHd, hTl⟩
    have hEqHd := computeModelWireMeta_tz_invariant_when_no_tz_fields d tz1 tz2 hd hHd
    have hEqTl := ih hTl
    simp only [List.mapM_cons, hEqHd]
    cases computeModelWireMeta d tz2 hd with
    | none => rfl
    | some _ => simp [hEqTl]

-- Theorem 6: If neither the base model nor any `select_related` target model has a
-- timezone-sensitive field, the computed wire metadata is completely TZ-invariant.
theorem selectRelatedWireMeta_tz_invariant_when_no_tz_field
    (d : WireDialect) (tz1 tz2 : WireTzState) (g : SelectRelatedGraph)
    (hNoTz : graphHasTzSensitiveField g = false) :
    computeSelectRelatedWireMeta d tz1 g = computeSelectRelatedWireMeta d tz2 g := by
  unfold graphHasTzSensitiveField at hNoTz
  rw [Bool.or_eq_false_iff] at hNoTz
  rcases hNoTz with ⟨hBase, hRels⟩
  unfold computeSelectRelatedWireMeta
  rw [computeModelWireMeta_tz_invariant_when_no_tz_fields d tz1 tz2 g.baseFields hBase]
  rw [relFields_tz_invariant d tz1 tz2 g.relFields hRels]

-- Theorem 7: When a `select_related` graph contains any TZ-sensitive field (base or joined),
-- cache key equality strictly requires TZ key equality (`wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2`).
theorem selectRelatedWireMeta_tz_key_required_when_tz_sensitive
    (relSig : List String) (alias : String) (d : WireDialect) (opsTag : Nat)
    (tz1 tz2 : WireTzState) (g : SelectRelatedGraph)
    (hTz : graphHasTzSensitiveField g = true)
    (hKeyEq :
      makeSrWireCacheKey relSig alias d opsTag tz1 (graphHasTzSensitiveField g) =
        makeSrWireCacheKey relSig alias d opsTag tz2 (graphHasTzSensitiveField g)) :
    wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2 := by
  simp only [makeSrWireCacheKey, hTz, ↓reduceIte, SrWireCacheKey.mk.injEq, Option.some.injEq] at hKeyEq
  exact hKeyEq.2.2.2.2

private theorem fieldWireCoercion_of_tzKey_eq
    (d : WireDialect) (tz1 tz2 : WireTzState) (fk : WireFieldKind)
    (hTzEq : wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2) :
    selectFieldWireCoercion d tz1 fk = selectFieldWireCoercion d tz2 fk := by
  cases fk with
  | datetime =>
    simp only [selectFieldWireCoercion, wireDateTimeCoercion]
    unfold wireCacheKeyOf at hTzEq
    cases hU1 : tz1.useTz <;> cases hU2 : tz2.useTz
    · simp only [hU1, hU2, Bool.false_eq_true, ↓reduceIte, WireModelCacheKey.mk.injEq] at hTzEq
      cases d
      · rfl
      · rcases hTzEq with ⟨_, _, hC, _⟩
        simp only [Option.some.injEq] at hC
        simp [hC]
    · simp [hU1, hU2] at hTzEq
    · simp [hU1, hU2] at hTzEq
    · simp only [hU1, hU2, ↓reduceIte, WireModelCacheKey.mk.injEq, Option.some.injEq] at hTzEq
      rcases hTzEq with ⟨_, _, hC, hA⟩
      simp [hC, hA]
  | _ => rfl

private theorem modelWireMeta_of_tzKey_eq
    (d : WireDialect) (tz1 tz2 : WireTzState) (fields : List WireFieldKind)
    (hTzEq : wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2) :
    computeModelWireMeta d tz1 fields = computeModelWireMeta d tz2 fields := by
  induction fields with
  | nil => rfl
  | cons hd tl ih =>
    unfold computeModelWireMeta at *
    simp only [List.mapM_cons, fieldWireCoercion_of_tzKey_eq d tz1 tz2 hd hTzEq]
    cases selectFieldWireCoercion d tz2 hd with
    | none => rfl
    | some _ => simp [ih]

private theorem relFields_of_tzKey_eq
    (d : WireDialect) (tz1 tz2 : WireTzState) (rels : List (List WireFieldKind))
    (hTzEq : wireCacheKeyOf d tz1 = wireCacheKeyOf d tz2) :
    rels.mapM (computeModelWireMeta d tz1) = rels.mapM (computeModelWireMeta d tz2) := by
  induction rels with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.mapM_cons, modelWireMeta_of_tzKey_eq d tz1 tz2 hd hTzEq]
    cases computeModelWireMeta d tz2 hd with
    | none => rfl
    | some _ => simp [ih]

-- Theorem 8: Equal `select_related` cache keys always imply identical computed wire metadata,
-- whether or not the graph contains TZ-sensitive fields.
theorem selectRelatedWireMeta_tz_key_eq_implies_same_result
    (relSig : List String) (alias : String) (d : WireDialect) (opsTag : Nat)
    (tz1 tz2 : WireTzState) (g : SelectRelatedGraph)
    (hKeyEq :
      makeSrWireCacheKey relSig alias d opsTag tz1 (graphHasTzSensitiveField g) =
        makeSrWireCacheKey relSig alias d opsTag tz2 (graphHasTzSensitiveField g)) :
    computeSelectRelatedWireMeta d tz1 g = computeSelectRelatedWireMeta d tz2 g := by
  cases hTz : graphHasTzSensitiveField g
  · exact selectRelatedWireMeta_tz_invariant_when_no_tz_field d tz1 tz2 g hTz
  · have hTzEq :=
      selectRelatedWireMeta_tz_key_required_when_tz_sensitive relSig alias d opsTag tz1 tz2 g hTz hKeyEq
    unfold computeSelectRelatedWireMeta
    rw [modelWireMeta_of_tzKey_eq d tz1 tz2 g.baseFields hTzEq]
    rw [relFields_of_tzKey_eq d tz1 tz2 g.relFields hTzEq]

-- Theorem 9: `getOrComputeSrWireMeta` always returns the exact uncached result and preserves
-- the `SrWireCacheSound` invariant across hits and misses.
theorem getOrComputeSrWireMeta_sound_and_preserves_invariant
    (cache : List SrWireCacheEntry)
    (relSig : List String) (alias : String) (d : WireDialect) (opsTag : Nat)
    (tz : WireTzState) (g : SelectRelatedGraph)
    (hSound : SrWireCacheSound g cache) :
    let res := getOrComputeSrWireMeta cache relSig alias d opsTag tz g
    res.1 = computeSelectRelatedWireMeta d tz g ∧ SrWireCacheSound g res.2 := by
  unfold getOrComputeSrWireMeta
  dsimp only
  cases hLook : lookupSrWireCache cache
      (makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g)) with
  | some cachedVal =>
    refine ⟨?_, hSound⟩
    unfold lookupSrWireCache at hLook
    cases hFind : cache.find?
        (fun e => e.key == makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g)) with
    | none => simp [hFind] at hLook
    | some e =>
      simp only [hFind, Option.map_some, Option.some.injEq] at hLook
      have hMem := List.mem_of_find?_eq_some hFind
      have hPred := List.find?_some hFind
      have hKeyEq :
          e.key = makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g) :=
        beq_iff_eq.mp hPred
      rw [← hLook]
      exact hSound e hMem relSig alias d opsTag tz hKeyEq
  | none =>
    refine ⟨rfl, ?_⟩
    intro e he rSig' al' d' op' tz' hEq'
    simp only [List.mem_cons] at he
    rcases he with rfl | hTail
    · have hKeyEq :
          makeSrWireCacheKey relSig alias d opsTag tz (graphHasTzSensitiveField g) =
            makeSrWireCacheKey rSig' al' d' op' tz' (graphHasTzSensitiveField g) := hEq'
      unfold makeSrWireCacheKey at hKeyEq
      simp only [SrWireCacheKey.mk.injEq] at hKeyEq
      rcases hKeyEq with ⟨rfl, rfl, rfl, rfl, _⟩
      exact selectRelatedWireMeta_tz_key_eq_implies_same_result relSig alias d opsTag tz tz' g hEq'
    · exact hSound e hTail rSig' al' d' op' tz' hEq'

-- Theorem 10: The empty `select_related` wire cache satisfies `SrWireCacheSound`.
theorem emptySrWireCache_sound (g : SelectRelatedGraph) : SrWireCacheSound g [] := by
  intro e he
  cases he

/-! ### Part 3: Debug-Cursor `SELECT col AS alias` Result-Tuple Invariance Proofs -/

-- Theorem 11: Adding `AS alias` to a column projection leaves its evaluated cell value identical.
theorem aliasedCol_eval_eq_col (row : Row) (colRef alias : String) :
    evalDebugProjItem row (.aliasedCol colRef alias) = evalDebugProjItem row (.col colRef) :=
  rfl

private theorem rewriteJoinedColAliases_preserves_tuple
    (aliases : List (Option String)) (items : List DebugProjItem) (row : Row) :
    evalDebugProjTuple (rewriteJoinedColAliases aliases items) row =
      evalDebugProjTuple items row := by
  induction aliases generalizing items with
  | nil => rfl
  | cons a restA ih =>
    cases items with
    | nil => rfl
    | cons item restI =>
      cases a with
      | none =>
        simp only [rewriteJoinedColAliases, evalDebugProjTuple, List.map_cons]
        exact congrArg (evalDebugProjItem row item :: ·) (ih restI)
      | some al =>
        cases item with
        | col ref =>
          simp only [rewriteJoinedColAliases, evalDebugProjTuple, List.map_cons,
            evalDebugProjItem]
          exact congrArg (row ref :: ·) (ih restI)
        | aliasedCol ref al0 =>
          simp only [rewriteJoinedColAliases, evalDebugProjTuple, List.map_cons]
          exact congrArg (evalDebugProjItem row (.aliasedCol ref al0) :: ·) (ih restI)
        | computed al0 f =>
          simp only [rewriteJoinedColAliases, evalDebugProjTuple, List.map_cons]
          exact congrArg (evalDebugProjItem row (.computed al0 f) :: ·) (ih restI)

-- Theorem 12: Applying debug-cursor column aliases preserves every projected tuple identically.
theorem applyDebugAliases_preserves_row_tuple
    (debugCursor queriesLogged : Bool)
    (aliases : List (Option String))
    (items : List DebugProjItem)
    (row : Row) :
    evalDebugProjTuple (applyDebugAliases debugCursor queriesLogged aliases items) row =
      evalDebugProjTuple items row := by
  unfold applyDebugAliases
  cases debugCursor <;> cases queriesLogged
  · rfl
  · exact rewriteJoinedColAliases_preserves_tuple aliases items row
  · exact rewriteJoinedColAliases_preserves_tuple aliases items row
  · exact rewriteJoinedColAliases_preserves_tuple aliases items row

-- Theorem 13: Applying debug-cursor column aliases preserves both row values and row ordering
-- across the entire result set.
theorem applyDebugAliases_preserves_rows_and_order
    (debugCursor queriesLogged : Bool)
    (aliases : List (Option String))
    (items : List DebugProjItem)
    (rows : List Row) :
    evalDebugProjRows (applyDebugAliases debugCursor queriesLogged aliases items) rows =
      evalDebugProjRows items rows := by
  unfold evalDebugProjRows
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    simp only [List.map_cons]
    rw [applyDebugAliases_preserves_row_tuple, ih]

-- Theorem 14: On the production path (`debugCursor = false` and `queriesLogged = false`),
-- `applyDebugAliases` is the exact identity function (zero SQL rewrite), whereas under debug
-- cursor / query logging a joined column paired with `some alias` receives `AS alias`.
theorem applyDebugAliases_noop_when_production_and_emits_when_debug
    (aliases : List (Option String))
    (items : List DebugProjItem)
    (colRef alias : String) :
    applyDebugAliases false false aliases items = items ∧
    ((applyDebugAliases true false [some alias] [.col colRef]).head?.bind projItemAlias) = some alias ∧
    ((applyDebugAliases false true [some alias] [.col colRef]).head?.bind projItemAlias) = some alias := by
  refine ⟨rfl, rfl, rfl⟩

/-! ### Part 4: Lock-Free Telemetry Counter Conservation Proof -/

private theorem foldl_stepLocked_acc (events : List Bool) (acc : TelemetryCounts) :
    events.foldl stepLockedTelemetry acc =
      { nativeExecs := acc.nativeExecs + events.length
        emptyShortCircuits := acc.emptyShortCircuits + events.count true } := by
  induction events generalizing acc with
  | nil => simp
  | cons b rest ih =>
    simp only [List.foldl_cons, ih, stepLockedTelemetry, List.length_cons, List.count_cons]
    cases b <;> simp <;> omega

-- Theorem 15: When hooks and suppression are inactive, the lock-free fast path produces the
-- exact same native execution and empty short-circuit counts as the locked reference store.
theorem lockFreeTelemetry_matches_locked_store (events : List Bool) :
    runLockFreeTelemetry events = runLockedTelemetry events := by
  unfold runLockFreeTelemetry runLockedTelemetry
  rw [foldl_stepLocked_acc]
  simp

end Stochelo
