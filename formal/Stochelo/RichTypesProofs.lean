import Stochelo.RichTypes

namespace Stochelo

/-- Theorem 1: Rich type DB encoding is exact round-trip and injective across
Decimal, Date, DateTime, Time, UUID, and NULL values. -/
theorem rich_encode_roundtrip (v : RichVal) :
    decodeRichDb (encodeRichDb v) = v := by
  cases v <;> rfl

theorem rich_encode_injective (a b : RichVal)
    (h : encodeRichDb a = encodeRichDb b) : a = b := by
  have hr := congrArg decodeRichDb h
  simpa [rich_encode_roundtrip] using hr

/-- Theorem 2: Rich type DB encoding preserves total order across Decimal, Date,
DateTime, Time, and UUID values. -/
theorem rich_order_preserving (a b : RichVal) :
    dbRichCmp (encodeRichDb a) (encodeRichDb b) = richCmp a b := by
  cases a <;> cases b <;> rfl

/-- Theorem 3: `only(*fields)` and `defer(*fields)` ALWAYS include the primary key
column whenever `pkCol ∈ allCols`, even if `pkCol` is deferred or omitted from `only`. -/
theorem defer_only_always_includes_pk
    (allCols : List String) (pkCol : String) (mode : DeferMode)
    (hpk : pkCol ∈ allCols) :
    pkCol ∈ projectColumns allCols pkCol mode := by
  cases mode with
  | deferSet ds =>
    simp [projectColumns, List.mem_filter, hpk]
  | onlySet os =>
    simp [projectColumns, List.mem_filter, hpk]

/-- Theorem 4: Hydrating under `defer()` / `only()` preserves every loaded column's
exact value and marks every omitted column as `DEFERRED` (and never marks PK deferred). -/
theorem hydrate_preserves_loaded_and_marks_deferred
    (allCols : List String) (pkCol : String) (mode : DeferMode) (row : Row) (col : String) :
    (col ∈ projectColumns allCols pkCol mode →
      hydrateDeferredRow allCols pkCol mode row col = .loaded (row col)) ∧
    (col ∉ projectColumns allCols pkCol mode →
      hydrateDeferredRow allCols pkCol mode row col = .deferred) := by
  constructor
  · intro hmem
    unfold hydrateDeferredRow
    simp [hmem]
  · intro hnotmem
    unfold hydrateDeferredRow
    simp [hnotmem]

/-- Theorem 5: Clearing deferrals (`defer(None)`) restores full column projection. -/
theorem defer_none_is_full_projection (allCols : List String) (pkCol : String) :
    projectColumns allCols pkCol (.deferSet []) = allCols := by
  unfold projectColumns
  simp

/-- Theorem 6: `in_bulk(id_list=[])` always produces the empty map regardless of table rows,
justifying the zero-query short-circuit. -/
theorem in_bulk_empty_list_zero_rows (rows : List Row) (keyCol : String) :
    evalInBulk rows keyCol (some []) = [] := rfl

/-- Theorem 7: When `keyCol` is unique (`Nodup`) across `rows`, `in_bulk(id_list=None)`
uniquely maps every row's key to that exact row and preserves cardinality. -/
private theorem lookupInBulk_map_unique
    (keyCol : String) :
    ∀ (rows : List Row),
      (rows.map (fun r => r keyCol)).Nodup →
      ∀ r ∈ rows, lookupInBulk (rows.map (fun x => (x keyCol, x))) (r keyCol) = some r
  | [], _, _, h => by cases h
  | x :: xs, hnodup, r, hmem => by
    rw [List.map_cons, List.nodup_cons] at hnodup
    rcases hnodup with ⟨hx_not_in, hxs_nodup⟩
    simp only [List.map_cons, lookupInBulk]
    rcases List.mem_cons.mp hmem with rfl | hrest
    · simp
    · have hne : (x keyCol == r keyCol) = false := by
        cases hbeq : (x keyCol == r keyCol) with
        | false => rfl
        | true =>
          have heq : x keyCol = r keyCol := beq_iff_eq.mp hbeq
          have hin : x keyCol ∈ xs.map (fun y => y keyCol) := by
            rw [heq]
            exact List.mem_map_of_mem hrest
          exact False.elim (hx_not_in hin)
      simp only [hne, Bool.false_eq_true, ↓reduceIte]
      exact lookupInBulk_map_unique keyCol xs hxs_nodup r hrest

theorem in_bulk_unique_key_mapping
    (rows : List Row) (keyCol : String)
    (huniq : (rows.map (fun r => r keyCol)).Nodup) :
    (evalInBulk rows keyCol none).length = rows.length ∧
    ∀ r ∈ rows, lookupInBulk (evalInBulk rows keyCol none) (r keyCol) = some r := by
  refine ⟨?_, ?_⟩
  · simp [evalInBulk]
  · exact lookupInBulk_map_unique keyCol rows huniq

/-- Theorem 8: `select_for_update` row-lock acquisition preserves the exact filtered row set. -/
theorem select_for_update_row_set_invariant
    (rows : List Row) (pred : Row → Bool) (spec : ForUpdateSpec) :
    evalSelectWithForUpdate rows pred spec = rows.filter pred := rfl

/-- Theorem 9: On any backend supporting `FOR UPDATE` (PostgreSQL), validation succeeds
only inside an atomic transaction block and never when both `nowait` and `skip_locked` are set. -/
theorem select_for_update_requires_transaction
    (ctx : LockExecContext) (spec : ForUpdateSpec)
    (hsupp : ctx.vendorSupportsForUpdate = true) :
    validateForUpdate ctx spec = .ok ↔
      ctx.inAtomicBlock = true ∧ !(spec.nowait && spec.skipLocked) = true := by
  unfold validateForUpdate
  rw [hsupp]
  cases spec.nowait <;> cases spec.skipLocked <;> cases ctx.inAtomicBlock <;> simp

/-- Theorem 10: Appending any list of `alias(...)` expressions (`selected = false`)
leaves the projected output columns completely invariant. -/
private theorem filter_unselected_empty :
    ∀ (aliases : List NamedExprSpec),
      (∀ a ∈ aliases, a.selected = false) →
      aliases.filter (fun e => e.selected) = []
  | [], _ => rfl
  | a :: rest, hall => by
    have ha : a.selected = false := hall a (List.mem_cons_self ..)
    have hrest : ∀ x ∈ rest, x.selected = false :=
      fun x hx => hall x (List.mem_cons_of_mem _ hx)
    simp [List.filter, ha, filter_unselected_empty rest hrest]

theorem alias_output_columns_invariant
    (baseCols : List String) (exprs aliases : List NamedExprSpec)
    (haliases : ∀ a ∈ aliases, a.selected = false) :
    outputColumnNames baseCols (exprs ++ aliases) = outputColumnNames baseCols exprs := by
  unfold outputColumnNames
  rw [List.filter_append, filter_unselected_empty aliases haliases, List.append_nil]

/-- Theorem 11: PostgreSQL `DISTINCT ON (cols...)` produces pairwise unique key tuples
for every returned row. -/
private theorem distinctOnAux_mem_not_seen
    (cols : List String) :
    ∀ (rows : List Row) (seen : List (List Val)) (k : List Val),
      k ∈ seen → k ∉ (distinctOnAux cols seen rows).map (rowKeyTuple cols)
  | [], _, _, _ => by simp [distinctOnAux]
  | r :: rest, seen, k, hk => by
    simp only [distinctOnAux]
    by_cases hc : seen.contains (rowKeyTuple cols r) = true
    · simp only [hc, ↓reduceIte]
      exact distinctOnAux_mem_not_seen cols rest seen k hk
    · simp only [hc, Bool.false_eq_true, ↓reduceIte, List.map_cons, List.mem_cons, not_or]
      constructor
      · intro heq
        have hmem : rowKeyTuple cols r ∈ seen := by rw [← heq]; exact hk
        exact hc (List.contains_iff_mem.mpr hmem)
      · exact distinctOnAux_mem_not_seen cols rest (rowKeyTuple cols r :: seen) k
          (List.mem_cons_of_mem _ hk)

private theorem distinctOnAux_keys_nodup
    (cols : List String) :
    ∀ (rows : List Row) (seen : List (List Val)),
      ((distinctOnAux cols seen rows).map (rowKeyTuple cols)).Nodup
  | [], _ => by simp [distinctOnAux]
  | r :: rest, seen => by
    simp only [distinctOnAux]
    by_cases hc : seen.contains (rowKeyTuple cols r) = true
    · simp only [hc, ↓reduceIte]
      exact distinctOnAux_keys_nodup cols rest seen
    · simp only [hc, Bool.false_eq_true, ↓reduceIte, List.map_cons, List.nodup_cons]
      refine ⟨?_, distinctOnAux_keys_nodup cols rest (rowKeyTuple cols r :: seen)⟩
      exact distinctOnAux_mem_not_seen cols rest (rowKeyTuple cols r :: seen)
        (rowKeyTuple cols r) (List.mem_cons_self ..)

theorem distinct_on_unique_keys (cols : List String) (rows : List Row) :
    ((evalDistinctOn cols rows).map (rowKeyTuple cols)).Nodup :=
  distinctOnAux_keys_nodup cols rows []

/-- Theorem 12: Bidirectional soundness of the rich-types query router. -/
theorem routeRichTypesQuery_sound (req : RichTypesRouteRequest) :
    routeRichTypesQuery req = .native ↔
      req.supportedVendor = true ∧
      req.concreteNonProxyModel = true ∧
      req.supportedRichTypesOnly = true ∧
      req.validDeferOrOnlyProjection = true ∧
      req.validForUpdateContext = true ∧
      req.validDistinctOnDialect = true ∧
      req.validAliasAndNamedValues = true ∧
      req.standardHydration = true := by
  unfold routeRichTypesQuery
  cases req
  simp

end Stochelo
