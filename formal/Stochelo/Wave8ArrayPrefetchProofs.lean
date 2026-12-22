import Stochelo.Wave8ArrayPrefetch

namespace Stochelo.Wave8ArrayPrefetch

/-!
# Wave 8 Formal Proofs: PostgreSQL 1D Array Codec, JSON Container `db_default`, and Custom `Prefetch`

Machine-checked proofs (complete, standard axioms only) for `Wave8ArrayPrefetch`.
-/

/-! ### 1. PostgreSQL 1D Array Codec & Direct-Wire Routing Proofs -/

/-- Theorem 1: 1D PostgreSQL binary array encode/decode round-trip is exact for NULL arrays,
empty arrays `[]`, and arbitrary 1D arrays with nullable elements. -/
theorem pgArray1D_roundtrip
    (elemOid : Nat) (val : Option (List (Option (List UInt8)))) :
    decodePgArray1D (encodePgArray1D elemOid val) = some val := by
  cases val with
  | none => rfl
  | some xs =>
    cases xs with
    | nil => rfl
    | cons x rest =>
      simp [encodePgArray1D, decodePgArray1D]

/-- Theorem 2: The `hasNull` header bit emitted by `encodePgArray1D` for any non-empty 1D array
is `true` if and only if at least one element is `none` (SQL `NULL`). -/
theorem pgArray1D_hasNull_flag_exact
    (elemOid : Nat) (x : Option (List UInt8)) (xs : List (Option (List UInt8))) :
    ∃ frame,
      encodePgArray1D elemOid (some (x :: xs)) = some frame ∧
      match frame with
      | .oneDim hasNull _ _ _ _ => (hasNull = true ↔ none ∈ (x :: xs))
      | _ => False := by
  refine ⟨.oneDim ((x :: xs).any Option.isNone) elemOid (x :: xs).length 1 (x :: xs), rfl, ?_⟩
  constructor
  · intro hAny
    rw [List.any_eq_true] at hAny
    rcases hAny with ⟨el, hMem, hNone⟩
    cases el with
    | none => exact hMem
    | some _ => simp [Option.isNone] at hNone
  · intro hMem
    rw [List.any_eq_true]
    exact ⟨none, hMem, rfl⟩

/-- Theorem 3: `decodePgArray1D` rejects any multi-dimensional (`ndim >= 2`) wire frame so
multi-dimensional arrays cleanly fall back rather than silently flattening. -/
theorem pgArray1D_rejects_multidim (ndim : Nat) :
    decodePgArray1D (some (.multiDim ndim)) = none := rfl

/-- Theorem 4: All 10 supported scalar element kinds map to injective PostgreSQL scalar OIDs
and injective PostgreSQL 1D array OIDs. -/
theorem pgArray_oids_injective (k1 k2 : PgArrayElemKind) :
    (pgArrayElemOid k1 = pgArrayElemOid k2 → k1 = k2) ∧
    (pgArrayOid k1 = pgArrayOid k2 → k1 = k2) := by
  cases k1 <;> cases k2 <;> simp [pgArrayElemOid, pgArrayOid]

/-- Theorem 5: Standard 1D PostgreSQL `ArrayField` (supported scalar base, no custom converter)
routes to `coerceArray` and is accepted on direct wire; any non-`ArrayField` custom field
routes to `coerceNone` and is rejected on PG array columns so custom converters remain intact. -/
theorem pgArray_coercion_routing_sound
    (m : ArrayFieldWireMeta) :
    (m.isPostgres = true ∧ m.isDjangoArrayField = true ∧
      m.isSupportedScalarBase = true ∧ m.hasCustomConverter = false →
      selectArrayWireCoercion m = .coerceArray ∧
      directWireAcceptsPgArrayCol (selectArrayWireCoercion m) = true) ∧
    (m.isDjangoArrayField = false →
      selectArrayWireCoercion m = .coerceNone ∧
      directWireAcceptsPgArrayCol (selectArrayWireCoercion m) = false) := by
  constructor
  · rintro ⟨hPg, hArr, hBase, hConv⟩
    simp [selectArrayWireCoercion, directWireAcceptsPgArrayCol, hPg, hArr, hBase, hConv]
  · intro hNotArr
    simp [selectArrayWireCoercion, directWireAcceptsPgArrayCol, hNotArr]

/-! ### 2. `JSONField` Container `db_default` Hydration & Freshness Proofs -/

/-- Helper lemma: every element in `hydrateJsonDefaultBatch base n c` has `addr >= base`. -/
private theorem hydrateJsonDefaultBatch_addr_ge
    (base n : Nat) (c : JsonContainerDefault) (h : HydratedContainer)
    (hMem : h ∈ hydrateJsonDefaultBatch base n c) :
    base ≤ h.addr := by
  induction n generalizing base with
  | zero => simp [hydrateJsonDefaultBatch] at hMem
  | succ k ih =>
    simp [hydrateJsonDefaultBatch] at hMem
    rcases hMem with rfl | hTail
    · exact Nat.le_refl _
    · have hGe := ih (base + 1) hTail
      omega

/-- Helper lemma: `hydrateJsonDefaultBatch` has length `n` and yields value `c` everywhere. -/
theorem hydrateJsonDefaultBatch_length_and_values
    (base n : Nat) (c : JsonContainerDefault) :
    (hydrateJsonDefaultBatch base n c).length = n ∧
    ∀ h ∈ hydrateJsonDefaultBatch base n c, h.value = c := by
  induction n generalizing base with
  | zero => simp [hydrateJsonDefaultBatch]
  | succ k ih =>
    obtain ⟨hLen, hVals⟩ := ih (base + 1)
    constructor
    · simp [hydrateJsonDefaultBatch, hLen]
    · intro h hMem
      simp [hydrateJsonDefaultBatch] at hMem
      rcases hMem with rfl | hTail
      · rfl
      · exact hVals h hTail

/-- Theorem 6: Fresh container hydration yields pairwise distinct heap addresses across every
hydrated instance in a batch, ruling out shared mutable container aliasing. -/
theorem json_db_default_batch_pairwise_fresh
    (base n : Nat) (c : JsonContainerDefault) :
    ((hydrateJsonDefaultBatch base n c).map (·.addr)).Nodup := by
  induction n generalizing base with
  | zero => simp [hydrateJsonDefaultBatch]
  | succ k ih =>
    simp only [hydrateJsonDefaultBatch, List.map_cons, List.nodup_cons]
    refine ⟨?_, ih (base + 1)⟩
    intro hIn
    rw [List.mem_map] at hIn
    rcases hIn with ⟨h, hMem, hEq⟩
    have hGe := hydrateJsonDefaultBatch_addr_ge (base + 1) k c h hMem
    omega

/-- Theorem 7: Sequential hydration of two instances from the same container `db_default`
produces two equal values at strictly distinct heap addresses. -/
theorem json_db_default_two_instances_no_alias
    (base : Nat) (c : JsonContainerDefault) (hasPyDef : Bool) :
    let spec : JsonFieldDefaultSpec :=
      { hasPythonDefault := hasPyDef, dbDefault := some c, hasCustomDecoder := false }
    let (next1, h1) := hydratePendingJsonDefault base .committed spec .dbDefaultSentinel
    let (_, h2) := hydratePendingJsonDefault next1 .committed spec .dbDefaultSentinel
    ∃ c1 c2, h1 = some c1 ∧ h2 = some c2 ∧ c1.value = c ∧ c2.value = c ∧ c1.addr ≠ c2.addr := by
  refine ⟨{ addr := base, value := c }, { addr := base + 1, value := c }, rfl, rfl, rfl, rfl, ?_⟩
  simp

/-- Theorem 8: On `IntegrityError` or `bulk_create(ignore_conflicts=True)`, `DatabaseDefault`
is never prematurely hydrated onto the instance, preserving Django rollback semantics. -/
theorem json_db_default_rollback_and_ignore_conflicts_preserve_sentinel
    (base : Nat) (spec : JsonFieldDefaultSpec) (inp : InsertFieldInput) :
    hydratePendingJsonDefault base .integrityError spec inp = (base, none) ∧
    hydratePendingJsonDefault base .ignoredConflict spec inp = (base, none) := by
  constructor <;> rfl

/-- Theorem 9: A `JSONField` with a custom `decoder` never takes inline constant hydration,
and an explicit user value is never overwritten by `db_default`. -/
theorem json_db_default_custom_decoder_and_explicit_guarded
    (base : Nat) (outcome : InsertOutcome) (spec : JsonFieldDefaultSpec) (tokens : List Nat) :
    (spec.hasCustomDecoder = true →
      canInlineHydrateJsonDefault spec = false ∧
      hydratePendingJsonDefault base outcome spec .dbDefaultSentinel = (base, none)) ∧
    hydratePendingJsonDefault base outcome spec (.explicitValue tokens) = (base, none) := by
  constructor
  · intro hDec
    refine ⟨?_, ?_⟩
    · simp [canInlineHydrateJsonDefault, hDec]
    · cases outcome <;> cases hDef : spec.dbDefault <;>
        simp [hydratePendingJsonDefault, hDec, hDef]
  · cases outcome <;> simp [hydratePendingJsonDefault]

/-! ### 3. Custom `Prefetch(queryset=..., to_attr=...)` Proofs -/

/-- Theorem 10: Empty parent list invariance: `runCustomPrefetchBatch` returns `[]` without
depending on rows or filters. -/
theorem custom_prefetch_empty_parents_invariant
    {Key Payload : Type} [DecidableEq Key]
    (customPred : PrefetchRow Key Payload → Bool)
    (orderedRows : List (PrefetchRow Key Payload)) :
    runCustomPrefetchBatch customPred orderedRows [] = [] := rfl

/-- Theorem 11: Every parent with `alreadyCached = true` (default relation cache or existing
`to_attr`) is left untouched (`none`) by `attachPrefetchForParent`. -/
theorem custom_prefetch_skips_cached_parent
    {Key Payload : Type} [DecidableEq Key]
    (filteredRows : List (PrefetchRow Key Payload))
    (k : Key) :
    attachPrefetchForParent filteredRows { parentKey := k, alreadyCached := true } = none := rfl

/-- Theorem 12: For every uncached parent, `runCustomPrefetchBatch` attaches the exact list of
payloads produced by filtering the ordered rows with `customPred` and matching `joinKey`,
preserving the exact relative order from the custom queryset's `order_by`. -/
theorem custom_prefetch_grouping_and_ordering_exact
    {Key Payload : Type} [DecidableEq Key]
    (customPred : PrefetchRow Key Payload → Bool)
    (orderedRows : List (PrefetchRow Key Payload))
    (p : PrefetchParent Key)
    (rest : List (PrefetchParent Key))
    (hUncached : p.alreadyCached = false) :
    runCustomPrefetchBatch customPred orderedRows (p :: rest) =
      some ((orderedRows.filter (fun r => customPred r && decide (r.joinKey = p.parentKey))).map (·.payload))
      :: rest.map (attachPrefetchForParent (orderedRows.filter customPred)) := by
  simp only [runCustomPrefetchBatch, List.map_cons, attachPrefetchForParent, hUncached,
    Bool.false_eq_true, ↓reduceIte, List.filter_filter]
  congr 2
  have hPred :
      (fun a : PrefetchRow Key Payload => decide (a.joinKey = p.parentKey) && customPred a) =
      (fun r : PrefetchRow Key Payload => customPred r && decide (r.joinKey = p.parentKey)) := by
    funext r
    exact Bool.and_comm _ _
  rw [hPred]

/-- Theorem 13: Deferred FK column augmentation (`_augment_deferred_for_required_attname`)
guarantees that the required join key `fkCol` is ALWAYS loaded for both `.only(...)` and
`.defer(...)`, while leaving the loaded/deferred status of every other column `c ≠ fkCol`
strictly unchanged. -/
theorem augmentDeferredForFk_loads_fk_and_preserves_other_cols
    (loadOnly : Bool) (cols : List String) (fkCol : String) :
    let res := augmentDeferredForFk loadOnly cols fkCol
    isColLoaded res.1 res.2 fkCol = true ∧
    ∀ c, c ≠ fkCol → isColLoaded res.1 res.2 c = isColLoaded loadOnly cols c := by
  cases loadOnly with
  | true =>
    by_cases hIn : fkCol ∈ cols
    · simp [augmentDeferredForFk, isColLoaded, hIn]
    · constructor
      · simp [augmentDeferredForFk, isColLoaded, hIn]
      · intro c hNe
        simp [augmentDeferredForFk, isColLoaded, hIn, hNe]
  | false =>
    constructor
    · simp [augmentDeferredForFk, isColLoaded, List.mem_filter]
    · intro c hNe
      simp [augmentDeferredForFk, isColLoaded, List.mem_filter, hNe]

/-- Theorem 14: Distinct `to_attr` names on the same relation produce distinct cache keys
(`done_queries` entries), so multiple `Prefetch` objects targeting the same relation with
different `to_attr` values never collide. -/
theorem distinct_to_attr_no_conflict
    (rel a1 a2 : String) (hNe : a1 ≠ a2) :
    prefetchCacheKey rel (some a1) ≠ prefetchCacheKey rel (some a2) := by
  simpa [prefetchCacheKey] using hNe

end Stochelo.Wave8ArrayPrefetch
