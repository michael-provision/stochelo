import Stochelo.CoverageExt
import Stochelo.Proofs

namespace Stochelo

/-!
# Extended Coverage Machine-Checked Proofs (`CoverageExtProofs.lean`)

12 machine-checked theorems covering date/time extracts, JSON paths, MTI joins, chunk streaming, boolean wrappers, and decimal comparisons:
1. `extract_null_propagation`
2. `extract_range_bounds`
3. `truncDate_preserves_ymd`
4. `evalJsonPath_append_assoc`
5. `evalJsonPath_missing_key_none`
6. `evalJsonPath_null_vs_missing_distinct`
7. `mti_inner_join_bijection_sound`
8. `iterChunkList_flatten_eq`
9. `iterChunkList_chunk_bounds`
10. `exprWrapper_q_2vl_sound`
11. `decimal_scaled_cmp_preserves_order`
12. `routeCoverageExt_sound`
-/

-- Theorem 1: Date/time component extractions propagate SQL NULL (`none`).
theorem extract_null_propagation :
    extractYear none = none ∧
    extractMonth none = none ∧
    extractDay none = none ∧
    extractHour none = none ∧
    extractMinute none = none ∧
    extractSecond none = none ∧
    truncDate none = none := by
  exact ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩

-- Theorem 2: Valid DateTime extractions satisfy exact calendar and clock range bounds.
theorem extract_range_bounds (dt : DateTimeVal) (hValid : ValidDateTime dt) :
    (∀ m, extractMonth (some dt) = some m → 1 ≤ m ∧ m ≤ 12) ∧
    (∀ d, extractDay (some dt) = some d → 1 ≤ d ∧ d ≤ 31) ∧
    (∀ h, extractHour (some dt) = some h → h ≤ 23) ∧
    (∀ mi, extractMinute (some dt) = some mi → mi ≤ 59) ∧
    (∀ s, extractSecond (some dt) = some s → s ≤ 59) := by
  rcases hValid with ⟨hm1, hm2, hd1, hd2, hh, hmi, hs⟩
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · intro m hm
    simp [extractMonth] at hm
    subst hm
    exact ⟨hm1, hm2⟩
  · intro d hd
    simp [extractDay] at hd
    subst hd
    exact ⟨hd1, hd2⟩
  · intro h hhEq
    simp [extractHour] at hhEq
    subst hhEq
    exact hh
  · intro mi hmiEq
    simp [extractMinute] at hmiEq
    subst hmiEq
    exact hmi
  · intro s hsEq
    simp [extractSecond] at hsEq
    subst hsEq
    exact hs

-- Theorem 3: `TruncDate` preserves year, month, day and calendar validity.
theorem truncDate_preserves_ymd (dt : DateTimeVal) (hValid : ValidDateTime dt) :
    ∃ d : DateVal,
      truncDate (some dt) = some d ∧
      d.year = dt.year ∧ d.month = dt.month ∧ d.day = dt.day ∧ ValidDate d := by
  rcases hValid with ⟨hm1, hm2, hd1, hd2, _, _, _⟩
  exact ⟨{ year := dt.year, month := dt.month, day := dt.day }, rfl, rfl, rfl, rfl, ⟨hm1, hm2, hd1, hd2⟩⟩

-- Theorem 4: JSON path traversal is associative under path concatenation (`p1 ++ p2`).
theorem evalJsonPath_append_assoc (p1 p2 : List JsonStep) (v : JsonVal) :
    evalJsonPath (p1 ++ p2) v = (evalJsonPath p1 v).bind (evalJsonPath p2) := by
  induction p1 generalizing v with
  | nil =>
    simp [evalJsonPath]
  | cons s rest ih =>
    simp only [List.cons_append, evalJsonPath]
    cases hStep : evalJsonStep s v with
    | none => rfl
    | some v' =>
      simp only [Option.bind_some]
      exact ih v'

-- Theorem 5: Missing object key evaluates to `none` (SQL NULL) regardless of suffix path.
theorem evalJsonPath_missing_key_none
    (k : String) (entries : List (String × JsonVal)) (rest : List JsonStep)
    (hMiss : lookupObjKey k entries = none) :
    evalJsonPath (.key k :: rest) (.jObj entries) = none ∧
    evalJsonHasKey k (.jObj entries) = false ∧
    evalJsonPathIsNull (.key k :: rest) (some (.jObj entries)) = true := by
  have hStep : evalJsonStep (.key k) (.jObj entries) = none := hMiss
  refine ⟨?_, ?_, ?_⟩
  · simp [evalJsonPath, hStep]
  · simp [evalJsonHasKey, hStep]
  · simp [evalJsonPathIsNull, evalJsonPath, hStep]

-- Theorem 6: Present JSON `null` (`{"k": null}`) is strictly distinct from a missing key (`{}`):
-- `isnull=False` and `exact(None)=True` for present JSON `null`, whereas `isnull=True` and
-- `exact(None)=False` for a missing key.
theorem evalJsonPath_null_vs_missing_distinct
    (k : String) (entries : List (String × JsonVal))
    (hPresentNull : lookupObjKey k entries = some .jNull) :
    evalJsonPathIsNull [.key k] (some (.jObj entries)) = false ∧
    evalJsonPathExactNull [.key k] (some (.jObj entries)) = true ∧
    evalJsonHasKey k (.jObj entries) = true ∧
    evalJsonPathIsNull [.key k] (some (.jObj [])) = true ∧
    evalJsonPathExactNull [.key k] (some (.jObj [])) = false := by
  have hStep : evalJsonStep (.key k) (.jObj entries) = some .jNull := hPresentNull
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · simp [evalJsonPathIsNull, evalJsonPath, hStep]
  · simp [evalJsonPathExactNull, evalJsonPath, hStep]
  · simp [evalJsonHasKey, hStep]
  · simp [evalJsonPathIsNull, evalJsonPath, evalJsonStep, lookupObjKey]
  · simp [evalJsonPathExactNull, evalJsonPath, evalJsonStep, lookupObjKey]

-- Theorem 7: Concrete Multi-Table Inheritance auto-parent INNER JOIN bijection soundness:
-- when every child row has a unique matching parent PK, the auto-parent INNER JOIN
-- preserves row count identically, maps child rows 1-to-1 in order, and pairs each child
-- with its matching parent row (`p.pk = c.parentPtr`).
theorem mti_inner_join_bijection_sound
    (parents : List MtiParentRow) (children : List MtiChildRow)
    (hChain : MtiValidChain parents children) :
    (mtiInnerJoin parents children).length = children.length ∧
    (mtiInnerJoin parents children).map Prod.fst = children ∧
    (∀ pair ∈ mtiInnerJoin parents children,
      pair.2 ∈ parents ∧ pair.2.pk = pair.1.parentPtr) := by
  refine ⟨?_, ?_, ?_⟩
  · induction children with
    | nil => rfl
    | cons c cs ih =>
      have hc : ∃ p, parents.filter (fun r => r.pk == c.parentPtr) = [p] :=
        hChain c (List.mem_cons_self ..)
      have hcs : MtiValidChain parents cs :=
        fun x hx => hChain x (List.mem_cons_of_mem c hx)
      rcases hc with ⟨p, hp⟩
      simp only [mtiInnerJoin, List.flatMap_cons, hp, List.map_cons, List.map_nil,
        List.cons_append, List.nil_append, List.length_cons]
      have hRec := ih hcs
      simpa [mtiInnerJoin] using congrArg Nat.succ hRec
  · induction children with
    | nil => rfl
    | cons c cs ih =>
      have hc : ∃ p, parents.filter (fun r => r.pk == c.parentPtr) = [p] :=
        hChain c (List.mem_cons_self ..)
      have hcs : MtiValidChain parents cs :=
        fun x hx => hChain x (List.mem_cons_of_mem c hx)
      rcases hc with ⟨p, hp⟩
      simp only [mtiInnerJoin, List.flatMap_cons, hp, List.map_cons, List.map_nil,
        List.cons_append, List.nil_append]
      have hRec := ih hcs
      simpa [mtiInnerJoin] using congrArg (List.cons c) hRec
  · intro pair hMem
    simp only [mtiInnerJoin, List.mem_flatMap, List.mem_map, List.mem_filter, beq_iff_eq] at hMem
    rcases hMem with ⟨c, _, p, ⟨hpIn, hpPk⟩, hEq⟩
    cases hEq
    exact ⟨hpIn, hpPk⟩

-- Theorem 8: `iterator(chunk_size)` streaming equivalence: flattening chunks recovers the exact list.
theorem iterChunkList_flatten_eq {α : Type} (k : Nat) (xs : List α) (hk : 0 < k) :
    (iterChunkList k xs).flatten = xs := by
  have hkNe : k ≠ 0 := Nat.ne_of_gt hk
  suffices ∀ (n : Nat) (ys : List α), ys.length ≤ n → (iterChunkList k ys).flatten = ys by
    exact this xs.length xs (Nat.le_refl _)
  intro n
  induction n with
  | zero =>
    intro ys hLen
    cases ys with
    | nil =>
      rw [iterChunkList]
      simp [hkNe]
    | cons _ _ =>
      simp at hLen
  | succ n ih =>
    intro ys hLen
    cases ys with
    | nil =>
      rw [iterChunkList]
      simp [hkNe]
    | cons y ys' =>
      rw [iterChunkList]
      simp only [hkNe, ↓reduceDIte, List.flatten_cons]
      have hTailLen : ((y :: ys').drop k).length ≤ n := by
        simp only [List.length_drop, List.length_cons] at hLen ⊢
        omega
      rw [ih ((y :: ys').drop k) hTailLen]
      exact List.take_append_drop k (y :: ys')

-- Theorem 9: Every chunk emitted by `iterChunkList` for `k > 0` is non-empty and has length at most `k`.
theorem iterChunkList_chunk_bounds {α : Type} (k : Nat) (xs : List α) (c : List α)
    (hk : 0 < k) (hMem : c ∈ iterChunkList k xs) :
    0 < c.length ∧ c.length ≤ k := by
  have hkNe : k ≠ 0 := Nat.ne_of_gt hk
  suffices ∀ (n : Nat) (ys : List α), ys.length ≤ n → c ∈ iterChunkList k ys →
      0 < c.length ∧ c.length ≤ k by
    exact this xs.length xs (Nat.le_refl _) hMem
  intro n
  induction n with
  | zero =>
    intro ys hLen hIn
    cases ys with
    | nil =>
      rw [iterChunkList] at hIn
      simp [hkNe] at hIn
    | cons _ _ =>
      simp at hLen
  | succ n ih =>
    intro ys hLen hIn
    cases ys with
    | nil =>
      rw [iterChunkList] at hIn
      simp [hkNe] at hIn
    | cons y ys' =>
      rw [iterChunkList] at hIn
      simp only [hkNe, ↓reduceDIte, List.mem_cons] at hIn
      rcases hIn with rfl | hInTail
      · constructor
        · simp only [List.length_take, List.length_cons]
          omega
        · exact List.length_take_le k (y :: ys')
      · have hTailLen : ((y :: ys').drop k).length ≤ n := by
          simp only [List.length_drop, List.length_cons] at hLen ⊢
          omega
        exact ih ((y :: ys').drop k) hTailLen hInTail

-- Theorem 10: `ExpressionWrapper(Q(...))` boolean coercion 2VL soundness:
-- (a) Coercing SQL TriBool to Bool (`getD false`) agrees with Django `evalFilterDjango`.
-- (b) Under 2VL strict compilation (and for any negated `~Q` expression), evaluation NEVER
--     produces SQL `UNKNOWN` (`none`) and yields `some (evalFilterDjango node row)`.
theorem exprWrapper_q_2vl_sound (schema : TableSchema) (node : FilterNode) (row : Row)
    (hwt : RowWellTyped schema row) (hwf : FilterWellFormed node) :
    (evalBoolWrapper schema node row).getD false = evalFilterDjango node row ∧
    evalBoolWrapperStrict schema node row = some (evalFilterDjango node row) ∧
    evalBoolWrapper schema (.not node) row = some (!(evalFilterDjango node row)) := by
  refine ⟨?_, ?_, ?_⟩
  · have hSound := compileFilter_sound schema node row hwt hwf
    unfold evalBoolWrapper
    rw [← hSound]
    cases evalSqlExpr (compileFilter schema false node) row <;> rfl
  · have hExact := compileFilter_negated_exact schema node row hwt hwf
    unfold evalBoolWrapperStrict
    rw [hExact]
    cases evalFilterDjango node row <;> rfl
  · have hExact := compileFilter_negated_exact schema node row hwt hwf
    unfold evalBoolWrapper
    simp only [compileFilter, evalSqlExpr]
    rw [hExact, TriBool.not_ofBool]
    cases evalFilterDjango node row <;> rfl

-- Theorem 11: Scaled decimal numeric comparison (`CAST(... AS NUMERIC)`) preserves exact
-- order for any non-negative decimal scale factor `10^scale`.
theorem decimal_scaled_cmp_preserves_order (a b : Int) (scale : Nat) :
    (a * scalePow10 scale < b * scalePow10 scale ↔ a < b) ∧
    (a * scalePow10 scale = b * scalePow10 scale ↔ a = b) := by
  have hPosNat : 0 < 10 ^ scale := Nat.pow_pos (by decide : 0 < 10)
  have hPos : (0 : Int) < scalePow10 scale := by
    unfold scalePow10
    exact Int.ofNat_lt.mpr hPosNat
  have hNe : scalePow10 scale ≠ 0 := by omega
  constructor
  · constructor
    · intro h
      have hSub : 0 < (b - a) * scalePow10 scale := by
        rw [Int.sub_mul]
        omega
      by_cases hLt : a < b
      · exact hLt
      · have hLe : b - a ≤ 0 := by omega
        have hProdLe : (b - a) * scalePow10 scale ≤ 0 :=
          Int.mul_nonpos_of_nonpos_of_nonneg hLe (by omega)
        omega
    · intro h
      exact Int.mul_lt_mul_of_pos_right h hPos
  · constructor
    · intro h
      exact Int.eq_of_mul_eq_mul_right hNe h
    · intro h
      rw [h]

-- Theorem 12: Extended coverage router bidirectional soundness.
theorem routeCoverageExt_sound (req : CoverageExtRouteRequest) :
    routeCoverageExt req = .native ↔
      req.supportedVendor = true ∧
      req.validSchemaOrLinearMti = true ∧
      req.readOnlyIfMti = true ∧
      req.dateTimeTzSafe = true ∧
      req.supportedLookupOrExpr = true ∧
      req.positiveChunkSizeIfIterator = true ∧
      req.prefetchHasChunkSizeIfIterator = true ∧
      req.standardModelHydration = true := by
  unfold routeCoverageExt
  cases req
  simp

end Stochelo
