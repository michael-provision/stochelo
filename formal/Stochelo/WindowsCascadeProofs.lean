import Stochelo.WindowsCascade

namespace Stochelo

/-- Theorem 1: `ROW_NUMBER()` over a partition produces `1..k` (starting at 1) with no duplicates. -/
theorem rowNumber_starts_at_one_and_unique {α : Type} (partition : List α) :
    (evalRowNumber partition).length = partition.length ∧
    (∀ (i : Nat) (h : i < (evalRowNumber partition).length),
      (evalRowNumber partition)[i] = i + 1) ∧
    (evalRowNumber partition).Nodup := by
  refine ⟨?_, ?_, ?_⟩
  · simp [evalRowNumber]
  · intro i h
    simp [evalRowNumber]
  · simp only [evalRowNumber, List.Nodup, List.pairwise_map]
    exact List.nodup_range.imp (fun h hEq => h (Nat.succ.inj hEq))

/-- Helper: filtering a list with a weaker predicate produces at least as many elements. -/
private theorem filter_length_le_of_imp {α : Type} (p q : α → Bool)
    (himp : ∀ x, p x = true → q x = true) :
    ∀ (xs : List α), (xs.filter p).length ≤ (xs.filter q).length
  | [] => Nat.le_refl 0
  | x :: xs => by
    simp only [List.filter_cons]
    have ih := filter_length_le_of_imp p q himp xs
    cases hp : p x
    · cases q x <;> simp <;> omega
    · have hq : q x = true := himp x hp
      simp [hq]
      omega

/-- Helper: if `a ∈ xs`, `p a = false`, `q a = true`, and `p → q`, then `filter q` is strictly longer. -/
private theorem filter_length_lt_of_witness {α : Type} (p q : α → Bool)
    (himp : ∀ x, p x = true → q x = true) :
    ∀ (xs : List α) (a : α), a ∈ xs → p a = false → q a = true →
      (xs.filter p).length < (xs.filter q).length
  | [], _, hmem, _, _ => by cases hmem
  | x :: xs, a, hmem, hpa, hqa => by
    simp only [List.filter_cons]
    cases List.mem_cons.mp hmem with
    | inl hEq =>
      subst hEq
      simp only [hpa, hqa]
      have hle := filter_length_le_of_imp p q himp xs
      simp
      omega
    | inr hTail =>
      have ih := filter_length_lt_of_witness p q himp xs a hTail hpa hqa
      cases hp : p x
      · cases q x <;> simp <;> omega
      · have hq : q x = true := himp x hp
        simp [hq]
        omega

/-- Theorem 2: `RANK()` assigns equal rank to tied order keys, is monotone non-decreasing on
sorted keys, and strictly increases across distinct keys. -/
theorem rank_monotone_and_ties_equal (keys : List Int)
    (i j : Nat) (hi : i < keys.length) (hj : j < keys.length) :
    let ranks := evalRank keys
    have hir : i < ranks.length := by simp [ranks, evalRank, hi]
    have hjr : j < ranks.length := by simp [ranks, evalRank, hj]
    (keys[i] = keys[j] → ranks[i] = ranks[j]) ∧
    (keys[i] ≤ keys[j] → ranks[i] ≤ ranks[j]) ∧
    (keys[i] < keys[j] → ranks[i] < ranks[j]) := by
  intro ranks hir hjr
  have hri : ranks[i] = rankOfKey keys keys[i] := by simp [ranks, evalRank]
  have hrj : ranks[j] = rankOfKey keys keys[j] := by simp [ranks, evalRank]
  refine ⟨?_, ?_, ?_⟩
  · intro heq
    rw [hri, hrj, heq]
  · intro hle
    rw [hri, hrj]
    unfold rankOfKey
    have hsub := filter_length_le_of_imp
      (fun x => decide (x < keys[i]))
      (fun x => decide (x < keys[j]))
      (fun x hx => by
        simp only [decide_eq_true_eq] at hx ⊢
        omega)
      keys
    omega
  · intro hlt
    rw [hri, hrj]
    unfold rankOfKey
    have hstrict := filter_length_lt_of_witness
      (fun x => decide (x < keys[i]))
      (fun x => decide (x < keys[j]))
      (fun x hx => by
        simp only [decide_eq_true_eq] at hx ⊢
        omega)
      keys keys[i] (List.getElem_mem hi)
      (by simp) (by simp [hlt])
    omega

/-- Helper invariant for `evalDenseRankAux`: starting from `some prev` at current rank `cur`,
every emitted rank `r` is `≥ cur`, and every integer `m` strictly between `cur` and `r`
(i.e. `cur < m ∧ m ≤ r`) is emitted in the result list. -/
private theorem denseRankAux_ge_and_contiguous :
    ∀ (xs : List Int) (prev : Int) (cur : Nat),
      (∀ r ∈ evalDenseRankAux xs (some prev) cur, cur ≤ r) ∧
      (∀ r ∈ evalDenseRankAux xs (some prev) cur, ∀ m, cur < m → m ≤ r →
        m ∈ evalDenseRankAux xs (some prev) cur)
  | [], _, _ => ⟨(fun _ h => nomatch h), (fun _ h => nomatch h)⟩
  | k :: rest, prev, cur => by
    simp only [evalDenseRankAux]
    cases htie : (k == prev)
    · simp only [Bool.false_eq_true, ↓reduceIte]
      have ⟨hge, hcont⟩ := denseRankAux_ge_and_contiguous rest k (cur + 1)
      refine ⟨?_, ?_⟩
      · intro r hr
        cases List.mem_cons.mp hr with
        | inl heq => omega
        | inr htail =>
          have := hge r htail
          omega
      · intro r hr m hlt hle
        by_cases hm : m = cur + 1
        · subst hm
          exact List.mem_cons_self ..
        · cases List.mem_cons.mp hr with
          | inl heq => omega
          | inr htail =>
            have hlt' : cur + 1 < m := by omega
            exact List.mem_cons_of_mem _ (hcont r htail m hlt' hle)
    · simp only [↓reduceIte]
      have ⟨hge, hcont⟩ := denseRankAux_ge_and_contiguous rest k cur
      refine ⟨?_, ?_⟩
      · intro r hr
        cases List.mem_cons.mp hr with
        | inl heq => omega
        | inr htail => exact hge r htail
      · intro r hr m hlt hle
        cases List.mem_cons.mp hr with
        | inl heq => omega
        | inr htail => exact List.mem_cons_of_mem _ (hcont r htail m hlt hle)

/-- Helper: `evalDenseRankAux` preserves list length. -/
private theorem denseRankAux_length :
    ∀ (xs : List Int) (prev : Option Int) (cur : Nat),
      (evalDenseRankAux xs prev cur).length = xs.length
  | [], _, _ => rfl
  | _ :: rest, none, _ => by
    simp [evalDenseRankAux, denseRankAux_length rest (some _) 1]
  | k :: rest, some prev, cur => by
    simp only [evalDenseRankAux, List.length_cons]
    rw [denseRankAux_length rest (some k)]

/-- Theorem 3: `DENSE_RANK()` starts at 1 for non-empty partitions and has zero gaps:
for every emitted rank `r` and every `m` with `1 ≤ m ≤ r`, `m` is also emitted. -/
theorem denseRank_no_gaps (sortedKeys : List Int) :
    (evalDenseRank sortedKeys).length = sortedKeys.length ∧
    (sortedKeys ≠ [] → 1 ∈ evalDenseRank sortedKeys) ∧
    (∀ r ∈ evalDenseRank sortedKeys, 1 ≤ r) ∧
    (∀ r ∈ evalDenseRank sortedKeys, ∀ m, 1 ≤ m → m ≤ r → m ∈ evalDenseRank sortedKeys) := by
  refine ⟨denseRankAux_length sortedKeys none 0, ?_, ?_, ?_⟩
  · intro hne
    cases sortedKeys with
    | nil => exact absurd rfl hne
    | cons k rest =>
      simp only [evalDenseRank, evalDenseRankAux]
      exact List.mem_cons_self ..
  · intro r hr
    cases sortedKeys with
    | nil => simp [evalDenseRank, evalDenseRankAux] at hr
    | cons k rest =>
      simp only [evalDenseRank, evalDenseRankAux] at hr
      cases List.mem_cons.mp hr with
      | inl heq => omega
      | inr htail => exact (denseRankAux_ge_and_contiguous rest k 1).1 r htail
  · intro r hr m h1 hmr
    cases sortedKeys with
    | nil => simp [evalDenseRank, evalDenseRankAux] at hr
    | cons k rest =>
      simp only [evalDenseRank, evalDenseRankAux] at hr ⊢
      by_cases hm1 : m = 1
      · subst hm1
        exact List.mem_cons_self ..
      · cases List.mem_cons.mp hr with
        | inl heq => omega
        | inr htail =>
          exact List.mem_cons_of_mem _
            ((denseRankAux_ge_and_contiguous rest k 1).2 r htail m (by omega) hmr)

/-- Theorem 4: `GREATEST`/`LEAST` null handling (SQLite propagates NULL; PostgreSQL skips NULL)
and integer monotonicity (`Greatest(a, b) >= a`, `Least(a, b) <= a`). -/
theorem greatest_least_null_laws (x : Val) (d : Dialect) (a b : Int) :
    (evalGreatestPair .sqlite .null x = .null ∧
     evalGreatestPair .sqlite x .null = .null ∧
     evalLeastPair .sqlite .null x = .null ∧
     evalLeastPair .sqlite x .null = .null) ∧
    (evalGreatestPair .postgres .null x = x ∧
     evalGreatestPair .postgres x .null = x ∧
     evalLeastPair .postgres .null x = x ∧
     evalLeastPair .postgres x .null = x) ∧
    (evalGreatestPair d (.int a) (.int b) = .int (max a b) ∧
     max a b ≥ a ∧ max a b ≥ b ∧
     evalLeastPair d (.int a) (.int b) = .int (min a b) ∧
     min a b ≤ a ∧ min a b ≤ b) := by
  refine ⟨?_, ?_, ?_⟩
  · cases x <;> simp [evalGreatestPair, evalLeastPair]
  · cases x <;> simp [evalGreatestPair, evalLeastPair]
  · refine ⟨rfl, ?_, ?_, rfl, ?_, ?_⟩ <;> omega

/-- Partition helper: `filter p` + `filter (!p)` lengths sum to original length. -/
private theorem filter_partition_length {α : Type} (p : α → Bool) :
    ∀ (xs : List α), (xs.filter p).length + (xs.filter (fun e => !(p e))).length = xs.length
  | [] => rfl
  | x :: xs => by
    simp only [List.filter_cons]
    have ih := filter_partition_length p xs
    cases p x <;> simp <;> omega

/-- Helper: `cascadeExpand` only ever grows the `deleted` list (monotonicity). -/
private theorem cascadeExpand_subset (remaining : List (RowId × RowId)) (deleted : List RowId) :
    ∀ x, x ∈ deleted → x ∈ cascadeExpand remaining deleted := by
  intro x hx
  unfold cascadeExpand
  dsimp only
  split
  · exact hx
  · rename_i hNotEmpty
    let stepPred := fun (e : RowId × RowId) => deleted.contains e.2 && !(deleted.contains e.1)
    let newly := remaining.filter stepPred
    let rest := remaining.filter (fun e => !(stepPred e))
    have hPart := filter_partition_length stepPred remaining
    have hPos : 0 < newly.length := by
      cases hN : newly with
      | nil =>
        have : (remaining.filter stepPred).isEmpty = true := by
          change newly.isEmpty = true
          rw [hN]
          rfl
        exact absurd this hNotEmpty
      | cons _ _ => simp
    have hLt : rest.length < remaining.length := by
      change (remaining.filter (fun e => !(stepPred e))).length < remaining.length
      have : newly.length = (remaining.filter stepPred).length := rfl
      omega
    exact cascadeExpand_subset rest (deleted ++ newly.map Prod.fst) x (List.mem_append_left _ hx)
termination_by remaining.length
decreasing_by exact hLt

/-- Helper: at termination, `cascadeExpand remaining deleted` is closed under every edge in `remaining`. -/
private theorem cascadeExpand_closed (remaining : List (RowId × RowId)) (deleted : List RowId) :
    ∀ e ∈ remaining, e.2 ∈ cascadeExpand remaining deleted → e.1 ∈ cascadeExpand remaining deleted := by
  intro e he hp
  unfold cascadeExpand at hp ⊢
  dsimp only at hp ⊢
  split at hp
  · rename_i hEmpty
    simp only [hEmpty, ↓reduceDIte]
    have hpC : deleted.contains e.2 = true := List.contains_iff_mem.mpr hp
    cases hcC : deleted.contains e.1 with
    | true => exact List.contains_iff_mem.mp hcC
    | false =>
      have hIn : e ∈ remaining.filter (fun e => deleted.contains e.2 && !(deleted.contains e.1)) :=
        List.mem_filter.mpr ⟨he, by rw [hpC, hcC]; rfl⟩
      cases hF : remaining.filter (fun e => deleted.contains e.2 && !(deleted.contains e.1)) with
      | nil => rw [hF] at hIn; cases hIn
      | cons _ _ => rw [hF] at hEmpty; simp at hEmpty
  · rename_i hNotEmpty
    simp only [hNotEmpty]
    let stepPred := fun (e : RowId × RowId) => deleted.contains e.2 && !(deleted.contains e.1)
    let newly := remaining.filter stepPred
    let rest := remaining.filter (fun e => !(stepPred e))
    have hPart := filter_partition_length stepPred remaining
    have hPos : 0 < newly.length := by
      cases hN : newly with
      | nil =>
        have : (remaining.filter stepPred).isEmpty = true := by
          change newly.isEmpty = true
          rw [hN]
          rfl
        exact absurd this hNotEmpty
      | cons _ _ => simp
    have hLt : rest.length < remaining.length := by
      change (remaining.filter (fun e => !(stepPred e))).length < remaining.length
      have : newly.length = (remaining.filter stepPred).length := rfl
      omega
    cases hStep : stepPred e with
    | true =>
      have hMemNew : e ∈ newly := List.mem_filter.mpr ⟨he, hStep⟩
      have hMemFst : e.1 ∈ deleted ++ newly.map Prod.fst :=
        List.mem_append_right _ (List.mem_map.mpr ⟨e, hMemNew, rfl⟩)
      exact cascadeExpand_subset rest (deleted ++ newly.map Prod.fst) e.1 hMemFst
    | false =>
      have hMemRest : e ∈ rest := List.mem_filter.mpr ⟨he, by simp [hStep]⟩
      exact cascadeExpand_closed rest (deleted ++ newly.map Prod.fst) e hMemRest hp
termination_by remaining.length
decreasing_by exact hLt

/-- Theorem 5: Transitive `CASCADE` deletion preserves foreign-key integrity:
if the database initially satisfies `FkIntegrity nodes edges`, then deleting `roots` and all
transitively reachable `CASCADE` descendants leaves zero dangling foreign keys. -/
theorem cascade_delete_preserves_fk_integrity
    (nodes : List RowId) (edges : List (RowId × RowId)) (roots : List RowId)
    (hValid : FkIntegrity nodes edges) :
    FkIntegrity (applyCascadeDelete nodes edges roots) edges := by
  intro e he hcSurv
  simp only [applyCascadeDelete, List.mem_filter, Bool.not_eq_true'] at hcSurv ⊢
  obtain ⟨hcNodes, hcNotDel⟩ := hcSurv
  have hpNodes : e.2 ∈ nodes := hValid e he hcNodes
  refine ⟨hpNodes, ?_⟩
  cases h : (cascadeClosure edges roots).contains e.2 with
  | false => rfl
  | true =>
    have hpMem : e.2 ∈ cascadeClosure edges roots := List.contains_iff_mem.mp h
    have hcMem : e.1 ∈ cascadeClosure edges roots :=
      cascadeExpand_closed edges roots e he hpMem
    have hcTrue : (cascadeClosure edges roots).contains e.1 = true :=
      List.contains_iff_mem.mpr hcMem
    rw [hcTrue] at hcNotDel
    cases hcNotDel

/-- Theorem 6: Deleting parents with `SET_NULL` children preserves every child row (exact same
count and PKs), nulls every FK pointing to a deleted parent, and leaves zero dangling FKs. -/
theorem set_null_delete_preserves_children
    (delPks : List RowId) (children : List (RowId × Option RowId)) :
    (applySetNullDelete delPks children).length = children.length ∧
    (applySetNullDelete delPks children).map Prod.fst = children.map Prod.fst ∧
    (∀ c ∈ applySetNullDelete delPks children,
      ∀ pid, c.2 = some pid → pid ∉ delPks) := by
  refine ⟨?_, ?_, ?_⟩
  · simp [applySetNullDelete]
  · simp only [applySetNullDelete, List.map_map]
    congr 1
    funext ⟨cid, fk⟩
    cases fk with
    | none => rfl
    | some pid =>
      simp only [Function.comp_apply]
      cases delPks.contains pid <;> rfl
  · intro c hc pid hfk
    simp only [applySetNullDelete, List.mem_map] at hc
    obtain ⟨⟨cid, origFk⟩, _, hEq⟩ := hc
    cases origFk with
    | none =>
      simp only at hEq
      rw [← hEq] at hfk
      cases hfk
    | some origPid =>
      cases hC : delPks.contains origPid with
      | true =>
        simp only [hC, ↓reduceIte] at hEq
        rw [← hEq] at hfk
        cases hfk
      | false =>
        simp only [hC, Bool.false_eq_true, ↓reduceIte] at hEq
        rw [← hEq] at hfk
        cases hfk
        intro hMem
        have hT : delPks.contains pid = true := List.contains_iff_mem.mpr hMem
        rw [hT] at hC
        cases hC

/-- Theorem 7: `PROTECT` raises/blocks deletion iff at least one referencing child row exists. -/
theorem protect_blocks_delete_when_referenced
    (delPks : List RowId) (children : List (RowId × Option RowId)) :
    protectCheck delPks children = true ↔
      ∃ c ∈ children, ∃ pid, c.2 = some pid ∧ pid ∈ delPks := by
  unfold protectCheck
  rw [List.any_eq_true]
  constructor
  · rintro ⟨c, hc, hMatch⟩
    cases hFk : c.2 with
    | none => rw [hFk] at hMatch; cases hMatch
    | some pid =>
      rw [hFk] at hMatch
      exact ⟨c, hc, pid, hFk, List.contains_iff_mem.mp hMatch⟩
  · rintro ⟨c, hc, pid, hFk, hMem⟩
    refine ⟨c, hc, ?_⟩
    rw [hFk]
    exact List.contains_iff_mem.mpr hMem

/-- Theorem 8: Bidirectional soundness of the window-functions and cascade-deletion router. -/
theorem routeWindowsCascade_sound (req : WindowsCascadeRouteRequest) :
    routeWindowsCascade req = .native ↔
      req.supportedVendor = true ∧
      req.concreteNonProxyGraph = true ∧
      req.supportedWindowOrFuncOnly = true ∧
      req.backendSupportsWindowFeatures = true ∧
      req.noWindowInFilterOrWrite = true ∧
      req.noDeleteSignalsInGraph = true ∧
      req.noGenericRelationsInGraph = true ∧
      req.supportedOnDeleteActionsOnly = true ∧
      req.noNonNullableCycle = true := by
  unfold routeWindowsCascade
  cases req
  simp

/-- Theorem 9: `RESTRICT` blocks deletion iff there exists a referencing child that is NOT also
scheduled for deletion via a `CASCADE` path (diamond `RESTRICT` + `CASCADE` rule). -/
theorem restrict_blocks_iff_uncascaded_child_exists
    (delPks cascadedChildPks : List RowId) (children : List (RowId × Option RowId)) :
    restrictCheck delPks cascadedChildPks children = true ↔
      ∃ c ∈ children, ∃ pid, c.2 = some pid ∧ pid ∈ delPks ∧ c.1 ∉ cascadedChildPks := by
  unfold restrictCheck
  rw [List.any_eq_true]
  constructor
  · rintro ⟨c, hc, hMatch⟩
    cases hFk : c.2 with
    | none => rw [hFk] at hMatch; cases hMatch
    | some pid =>
      rw [hFk] at hMatch
      simp only [Bool.and_eq_true, Bool.not_eq_true'] at hMatch
      refine ⟨c, hc, pid, hFk, List.contains_iff_mem.mp hMatch.1, ?_⟩
      intro hIn
      have hT := List.contains_iff_mem.mpr hIn
      rw [hT] at hMatch
      cases hMatch.2
  · rintro ⟨c, hc, pid, hFk, hMem, hNotCasc⟩
    refine ⟨c, hc, ?_⟩
    rw [hFk]
    simp only [Bool.and_eq_true, Bool.not_eq_true']
    refine ⟨List.contains_iff_mem.mpr hMem, ?_⟩
    cases hC : cascadedChildPks.contains c.1 with
    | false => rfl
    | true => exact absurd (List.contains_iff_mem.mp hC) hNotCasc

/-- Theorem 10: `LAG` and `LEAD` preserve partition length and return `defaultVal` at boundary
positions (`i < offset` for `LAG`, `i + offset ≥ n` for `LEAD`). -/
theorem lag_lead_boundary_laws (vals : List Val) (offset : Nat) (defaultVal : Val) :
    (evalLag vals offset defaultVal).length = vals.length ∧
    (evalLead vals offset defaultVal).length = vals.length ∧
    (∀ (i : Nat) (h : i < (evalLag vals offset defaultVal).length),
      i < offset → (evalLag vals offset defaultVal)[i] = defaultVal) ∧
    (∀ (i : Nat) (h : i < (evalLead vals offset defaultVal).length),
      vals.length ≤ i + offset → (evalLead vals offset defaultVal)[i] = defaultVal) := by
  refine ⟨by simp [evalLag], by simp [evalLead], ?_, ?_⟩
  · intro i h hlt
    simp [evalLag, hlt]
  · intro i h hge
    simp only [evalLead, List.getElem_map, List.getElem_range]
    have hNone : vals[i + offset]? = none := List.getElem?_eq_none hge
    simp [hNone]

end Stochelo
