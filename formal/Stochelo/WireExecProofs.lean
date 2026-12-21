import Stochelo.WireExec

namespace Stochelo

private theorem directWireHydrateRow_eq_dbapiHydrateRow :
    ∀ (specs : List WireColSpec) (buf : List WireVal),
      directWireHydrateRow specs buf = dbapiHydrateRow specs buf
  | [], [] => rfl
  | [], _ :: _ => rfl
  | _ :: _, [] => rfl
  | spec :: sRest, cell :: cRest => by
    simp only [directWireHydrateRow, dbapiHydrateRow, wireRowToDbapiTuple,
      List.zip_cons_cons, List.map_cons]
    congr 1
    exact directWireHydrateRow_eq_dbapiHydrateRow sRest cRest

/-- Theorem 1: Direct wire-buffer-to-object hydration produces identical outputs to
DB-API tuple hydration across all rows and supported column types
(`Int`, `Float`, `Str`, `Bool`, `Null`). -/
theorem directWireHydrate_eq_dbapiHydrate
    (specs : List WireColSpec) (rows : List (List WireVal)) :
    directWireHydrateRows specs rows = dbapiHydrateRows specs rows := by
  unfold directWireHydrateRows dbapiHydrateRows
  induction rows with
  | nil => rfl
  | cons row rest ih =>
    simp only [List.map_cons, directWireHydrateRow_eq_dbapiHydrateRow, ih]

/-- Theorem 2: Direct wire `values_list(flat=True)` hydration equals DB-API flat hydration. -/
theorem directWireHydrateFlat_eq_dbapiHydrateFlat
    (isBool : Bool) (rows : List (List WireVal)) :
    directWireHydrateFlat isBool rows = dbapiHydrateFlat isBool rows := by
  unfold directWireHydrateFlat dbapiHydrateFlat wireRowToDbapiTuple
  rfl

/-- Theorem 3: Boolean column coercion always preserves SQL `NULL`. -/
theorem coerceWireCell_preserves_null (isBool : Bool) :
    coerceWireCell isBool .null = .null := by
  cases isBool <;> rfl

/-- Theorem 4: Snapshot visibility soundness outside `transaction.atomic()`.
When `inAtomicBlock = false`, `autocommit = true`, and the transaction state is
well-formed, a separate Rust wire connection observes the exact same committed rows
as Django's connection. -/
theorem snapshotVisibility_sound_outside_atomic
    (st : DbVisibilityState)
    (hwf : txStateWellFormed st)
    (hNoAtomic : st.inAtomicBlock = false)
    (hAuto : st.autocommit = true) :
    observeDirectWire st = observeDjango st := by
  have hBuf : st.djangoTxBuf = none := hwf hNoAtomic hAuto
  simp [observeDirectWire, observeDjango, hBuf]

/-- Theorem 5: Writes executed outside `transaction.atomic()` with autocommit enabled
remain immediately visible to a separate Rust wire connection. -/
theorem snapshotVisibility_write_outside_atomic_sound
    (st : DbVisibilityState) (newRows : List Row)
    (hNoAtomic : st.inAtomicBlock = false)
    (hAuto : st.autocommit = true) :
    observeDirectWire (applyDjangoWrite st newRows) =
      observeDjango (applyDjangoWrite st newRows) := by
  simp [applyDjangoWrite, observeDirectWire, observeDjango, hNoAtomic, hAuto]

/-- Theorem 6 (Constructive Counterexample): Inside an active `transaction.atomic()` block,
a separate Rust wire connection misses uncommitted writes made on Django's connection,
proving why the `in_atomic_block` guard is mandatory. -/
theorem snapshotVisibility_unsound_inside_atomic :
    ∃ (st : DbVisibilityState) (newRows : List Row),
      st.inAtomicBlock = true ∧
      observeDirectWire (applyDjangoWrite st newRows) ≠
        observeDjango (applyDjangoWrite st newRows) := by
  let r : Row := fun _ => .int 1
  let st : DbVisibilityState := {
    committed := []
    djangoTxBuf := none
    inAtomicBlock := true
    autocommit := true
  }
  refine ⟨st, [r], rfl, ?_⟩
  simp [applyDjangoWrite, observeDirectWire, observeDjango, st]

/-- Theorem 7: After committing an active Django transaction, a separate Rust wire
connection observes the exact committed state matching Django's connection. -/
theorem snapshotVisibility_after_commit_sound (st : DbVisibilityState) :
    observeDirectWire (commitDjangoTx st) = observeDjango (commitDjangoTx st) := by
  simp [commitDjangoTx, observeDirectWire, observeDjango]

private theorem targetParamIndices_rewriteSegments (d : WireDialect) :
    ∀ (segs : List SqlSegment) (startIdx : Nat),
      targetParamIndices (rewriteSegments d segs startIdx) =
        List.range' startIdx (countPlaceholders segs)
  | [], _ => rfl
  | .raw _ :: rest, startIdx => by
    simp only [rewriteSegments, targetParamIndices, countPlaceholders]
    exact targetParamIndices_rewriteSegments d rest startIdx
  | .stringLit _ :: rest, startIdx => by
    simp only [rewriteSegments, targetParamIndices, countPlaceholders]
    exact targetParamIndices_rewriteSegments d rest startIdx
  | .quotedIdent _ :: rest, startIdx => by
    simp only [rewriteSegments, targetParamIndices, countPlaceholders]
    exact targetParamIndices_rewriteSegments d rest startIdx
  | .placeholder :: rest, startIdx => by
    cases d <;>
    · simp only [rewriteSegments, targetParamIndices, countPlaceholders, Nat.add_comm 1,
        List.range'_succ]
      congr 1
      exact targetParamIndices_rewriteSegments _ rest (startIdx + 1)

/-- Theorem 8: Rewriting Django `%s` placeholders to SQLite `?` or PostgreSQL `$1, $2, ...`
preserves exact parameter count and establishes an exact 1..N positional bijection,
leaving string literals and quoted identifiers untouched. -/
theorem placeholderRewrite_preserves_params
    (d : WireDialect) (segs : List SqlSegment) :
    (targetParamIndices (rewriteSegments d segs 1)).length = countPlaceholders segs ∧
    targetParamIndices (rewriteSegments d segs 1) = List.range' 1 (countPlaceholders segs) := by
  have hRange := targetParamIndices_rewriteSegments d segs 1
  refine ⟨?_, hRange⟩
  rw [hRange, List.length_range']

/-- Theorem 9: Single-quoted SQL string literals (including literals containing `%s`)
are preserved verbatim and emit zero bind parameters during placeholder rewriting. -/
theorem placeholderRewrite_ignores_stringLit
    (d : WireDialect) (lit : String) (startIdx : Nat) :
    rewriteSegments d [.stringLit lit] startIdx = [.stringLit lit] ∧
    targetParamIndices (rewriteSegments d [.stringLit lit] startIdx) = [] := by
  exact ⟨rfl, rfl⟩

/-- Theorem 10: Bidirectional soundness proof for Slice 11 direct wire execution routing. -/
theorem routeSlice11DirectWire_sound (req : Slice11WireRouteRequest) :
    routeSlice11DirectWire req = .directWire ↔
      req.directDriverEnabled = true ∧
      req.supportedVendor = true ∧
      req.notInAtomicBlock = true ∧
      req.autocommitEnabled = true ∧
      req.notDebugCursor = true ∧
      req.notQueriesLogged = true ∧
      req.notMemorySqlite = true ∧
      req.primitiveColumnsOnly = true ∧
      req.noCustomConverters = true ∧
      req.supportedParamsOnly = true := by
  unfold routeSlice11DirectWire
  cases req
  simp

end Stochelo
