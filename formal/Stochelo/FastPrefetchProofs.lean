import Stochelo.FastPrefetch

namespace Stochelo.FastPrefetch

/-!
# Fast Prefetch & `explain()` Machine-Checked Proofs (`FastPrefetchProofs.lean`)

Complete machine-checked theorems covering Rust fast prefetch and native `QuerySet.explain()` invariants
(standard Lean axioms only):

1.  `extractUniqueNonNull_mem_iff`
2.  `extractUniqueNonNull_nodup`
3.  `extractUniqueNonNull_sublist_filterMap`
4.  `extractUniqueNonNull_snoc_preserves_first_seen`
5.  `bucketLookup_groupReverseFk_eq_filter`
6.  `attachReverseFk_none_parent_empty`
7.  `attachReverseFk_unmatched_parent_empty`
8.  `groupReverseFk_child_conservation`
9.  `groupReverseFk_total_conservation`
10. `lookupIndexed_indexFirstSeen_eq_find`
11. `attachForwardFk_none_maps_to_none`
12. `attachForwardFk_toAttr_isolation`
13. `attachReverseO2o_missing_caches_none_sentinel`
14. `attachReverseO2o_matched_caches_child`
15. `bucketLookup_groupM2mPairs_eq_filterMap`
16. `groupM2mPairs_preserves_duplicate_multiplicity`
17. `attachM2m_none_parent_empty`
18. `compileExplain_preserves_sql_and_params`
19. `compileExplain_empty_short_circuit`
20. `validateExplainOptions_rejects_empty_and_comment`
-/

/-! ### Part 1: Unique Non-Null Attribute Extraction -/

private theorem extractUniqueStep_mem [BEq α] [LawfulBEq α]
    (acc : List α) (v : Option α) (x : α) :
    x ∈ extractUniqueStep acc v ↔ x ∈ acc ∨ v = some x := by
  cases v with
  | none =>
    simp [extractUniqueStep]
  | some k =>
    simp only [extractUniqueStep]
    by_cases h : k ∈ acc
    · have hc : acc.contains k = true := List.contains_iff_mem.mpr h
      simp only [hc, ↓reduceIte, Option.some.injEq]
      constructor
      · intro hx; exact Or.inl hx
      · rintro (hx | rfl)
        · exact hx
        · exact h
    · have hc : acc.contains k = false := by
        cases hv : acc.contains k
        · rfl
        · exact absurd (List.contains_iff_mem.mp hv) h
      simp only [hc, Bool.false_eq_true, ↓reduceIte, List.mem_append, List.mem_singleton,
        Option.some.injEq]
      constructor
      · rintro (hx | rfl)
        · exact Or.inl hx
        · exact Or.inr rfl
      · rintro (hx | rfl)
        · exact Or.inl hx
        · exact Or.inr rfl

private theorem foldl_extractUniqueStep_mem [BEq α] [LawfulBEq α]
    (vals : List (Option α)) (acc : List α) (x : α) :
    x ∈ vals.foldl extractUniqueStep acc ↔ x ∈ acc ∨ some x ∈ vals := by
  induction vals generalizing acc with
  | nil => simp
  | cons v rest ih =>
    simp only [List.foldl_cons, List.mem_cons]
    rw [ih, extractUniqueStep_mem]
    constructor
    · rintro ((h | h) | h)
      · exact Or.inl h
      · exact Or.inr (Or.inl h.symm)
      · exact Or.inr (Or.inr h)
    · rintro (h | (h | h))
      · exact Or.inl (Or.inl h)
      · exact Or.inl (Or.inr h.symm)
      · exact Or.inr h

-- Theorem 1: `extractUniqueNonNull` contains exactly the non-null values from input.
theorem extractUniqueNonNull_mem_iff [BEq α] [LawfulBEq α]
    (vals : List (Option α)) (x : α) :
    x ∈ extractUniqueNonNull vals ↔ some x ∈ vals := by
  unfold extractUniqueNonNull
  rw [foldl_extractUniqueStep_mem]
  simp

private theorem extractUniqueStep_nodup [BEq α] [LawfulBEq α]
    (acc : List α) (hnd : acc.Nodup) (v : Option α) :
    (extractUniqueStep acc v).Nodup := by
  cases v with
  | none => exact hnd
  | some k =>
    simp only [extractUniqueStep]
    by_cases h : k ∈ acc
    · have hc : acc.contains k = true := List.contains_iff_mem.mpr h
      rw [hc]
      exact hnd
    · have hc : acc.contains k = false := by
        cases hv : acc.contains k
        · rfl
        · exact absurd (List.contains_iff_mem.mp hv) h
      rw [hc]
      simp only [Bool.false_eq_true, ↓reduceIte]
      have hsing : ([k] : List α).Nodup := List.nodup_cons.mpr ⟨by simp, List.nodup_nil⟩
      exact List.nodup_append.mpr ⟨hnd, hsing, fun a ha b hb => by
        simp only [List.mem_singleton] at hb
        subst hb
        intro heq
        subst heq
        exact h ha⟩

private theorem foldl_extractUniqueStep_nodup [BEq α] [LawfulBEq α]
    (vals : List (Option α)) (acc : List α) (hnd : acc.Nodup) :
    (vals.foldl extractUniqueStep acc).Nodup := by
  induction vals generalizing acc with
  | nil => exact hnd
  | cons v rest ih =>
    simp only [List.foldl_cons]
    exact ih _ (extractUniqueStep_nodup acc hnd v)

-- Theorem 2: `extractUniqueNonNull` never produces duplicate keys.
theorem extractUniqueNonNull_nodup [BEq α] [LawfulBEq α] (vals : List (Option α)) :
    (extractUniqueNonNull vals).Nodup :=
  foldl_extractUniqueStep_nodup vals [] List.nodup_nil

private theorem foldl_extractUniqueStep_sublist [BEq α] [LawfulBEq α]
    (vals : List (Option α)) (acc : List α) :
    (vals.foldl extractUniqueStep acc).Sublist (acc ++ vals.filterMap id) := by
  induction vals generalizing acc with
  | nil => simp
  | cons v rest ih =>
    simp only [List.foldl_cons]
    cases v with
    | none =>
      simp only [extractUniqueStep, List.filterMap_cons]
      exact ih acc
    | some k =>
      simp only [extractUniqueStep, List.filterMap_cons, id_eq]
      by_cases h : acc.contains k
      · simp only [h, ↓reduceIte]
        have hsub := ih acc
        have hstep : (acc ++ rest.filterMap id).Sublist (acc ++ k :: rest.filterMap id) :=
          List.Sublist.append_left (List.sublist_cons_self k _) acc
        exact hsub.trans hstep
      · simp only [h, Bool.false_eq_true, ↓reduceIte]
        have hsub := ih (acc ++ [k])
        simpa [List.append_assoc] using hsub

-- Theorem 3: `extractUniqueNonNull` is a sublist of the non-null input values.
theorem extractUniqueNonNull_sublist_filterMap [BEq α] [LawfulBEq α]
    (vals : List (Option α)) :
    (extractUniqueNonNull vals).Sublist (vals.filterMap id) := by
  simpa [extractUniqueNonNull] using foldl_extractUniqueStep_sublist vals []

-- Theorem 4: Appending a new non-null key appends it at the tail; duplicates keep original position.
theorem extractUniqueNonNull_snoc_preserves_first_seen [BEq α] [LawfulBEq α]
    (vals : List (Option α)) (k : α) :
    extractUniqueNonNull (vals ++ [some k]) =
      if some k ∈ vals then extractUniqueNonNull vals
      else extractUniqueNonNull vals ++ [k] := by
  unfold extractUniqueNonNull
  rw [List.foldl_append, List.foldl_cons, List.foldl_nil]
  simp only [extractUniqueStep]
  have hmem : k ∈ vals.foldl extractUniqueStep [] ↔ some k ∈ vals :=
    extractUniqueNonNull_mem_iff vals k
  by_cases h : some k ∈ vals
  · have hc : (vals.foldl extractUniqueStep []).contains k = true :=
      List.contains_iff_mem.mpr (hmem.mpr h)
    simp only [hc, h, ↓reduceIte]
  · have hc : (vals.foldl extractUniqueStep []).contains k = false := by
      cases hv : (vals.foldl extractUniqueStep []).contains k
      · rfl
      · exact absurd (hmem.mp (List.contains_iff_mem.mp hv)) h
    simp only [hc, h, Bool.false_eq_true, ↓reduceIte]

/-! ### Part 2: Reverse-FK Bucket Grouping and Child Conservation -/

private theorem bucketLookup_bucketInsert_same [BEq K] [LawfulBEq K]
    (m : BucketMap K V) (k : K) (v : V) :
    bucketLookup (bucketInsert m k v) k = bucketLookup m k ++ [v] := by
  induction m with
  | nil => simp [bucketInsert, bucketLookup]
  | cons hd rest ih =>
    rcases hd with ⟨k', vs⟩
    simp only [bucketInsert]
    by_cases h : k' == k
    · simp [h, bucketLookup]
    · simp [h, bucketLookup, ih]

private theorem bucketLookup_bucketInsert_ne [BEq K] [LawfulBEq K]
    (m : BucketMap K V) (k1 k2 : K) (v : V) (hne : k1 ≠ k2) :
    bucketLookup (bucketInsert m k1 v) k2 = bucketLookup m k2 := by
  induction m with
  | nil =>
    have hneq : (k1 == k2) = false := beq_false_of_ne hne
    simp [bucketInsert, bucketLookup, hneq]
  | cons hd rest ih =>
    rcases hd with ⟨k', vs⟩
    simp only [bucketInsert]
    by_cases h1 : k' == k1
    · have hk' : k' = k1 := eq_of_beq h1
      subst hk'
      have hneq : (k' == k2) = false := beq_false_of_ne hne
      simp only [h1, ↓reduceIte, bucketLookup, hneq, Bool.false_eq_true]
    · simp only [h1, Bool.false_eq_true, ↓reduceIte, bucketLookup]
      by_cases h2 : k' == k2
      · simp only [h2, ↓reduceIte]
      · simp only [h2, Bool.false_eq_true, ↓reduceIte, ih]

private theorem bucketLookup_foldl_groupReverseFk [BEq K] [LawfulBEq K]
    (children : List (ChildRow K V)) (m : BucketMap K V) (k : K) :
    bucketLookup (children.foldl groupReverseFkStep m) k =
      bucketLookup m k ++ (children.filter (fun c => c.fk == some k)).map (·.val) := by
  induction children generalizing m with
  | nil => simp
  | cons c rest ih =>
    simp only [List.foldl_cons, groupReverseFkStep]
    cases hfk : c.fk with
    | none =>
      simp only [List.filter_cons, hfk, reduceCtorEq, beq_iff_eq, ↓reduceIte]
      exact ih m
    | some fk =>
      by_cases h : fk = k
      · subst h
        simp only [List.filter_cons, hfk, beq_self_eq_true, ↓reduceIte, List.map_cons]
        rw [ih, bucketLookup_bucketInsert_same]
        simp [List.append_assoc]
      · have hbeq : (some fk == some k) = false := by
          simp [h]
        simp only [List.filter_cons, hfk, hbeq, Bool.false_eq_true, ↓reduceIte]
        rw [ih, bucketLookup_bucketInsert_ne m fk k c.val h]

-- Theorem 5: Reverse-FK bucketing returns the exact filtered child slice in original order.
theorem bucketLookup_groupReverseFk_eq_filter [BEq K] [LawfulBEq K]
    (children : List (ChildRow K V)) (k : K) :
    bucketLookup (groupReverseFk children) k =
      (children.filter (fun c => c.fk == some k)).map (·.val) := by
  simpa [groupReverseFk, bucketLookup] using bucketLookup_foldl_groupReverseFk children [] k

-- Theorem 6: A parent with `pk = none` receives `[]`.
theorem attachReverseFk_none_parent_empty [BEq K]
    (children : List (ChildRow K V)) :
    attachReverseFk [{ pk := (none : Option K) }] children = [[]] := rfl

-- Theorem 7: A parent with no matching children receives `[]`.
theorem attachReverseFk_unmatched_parent_empty [BEq K] [LawfulBEq K]
    (k : K) (children : List (ChildRow K V))
    (hNoMatch : ∀ c ∈ children, c.fk ≠ some k) :
    attachReverseFk [{ pk := some k }] children = [[]] := by
  simp only [attachReverseFk, List.map_cons, List.map_nil, bucketLookup_groupReverseFk_eq_filter]
  have hfilt : children.filter (fun c => c.fk == some k) = [] := by
    rw [List.filter_eq_nil_iff]
    intro c hc
    simp [hNoMatch c hc]
  simp [hfilt]

private theorem sum_filter_disjoint_keys [BEq K] [LawfulBEq K]
    (pks : List K) (hnd : pks.Nodup) (children : List (ChildRow K V)) :
    (pks.map (fun k => (children.filter (fun c => c.fk == some k)).length)).sum =
      (children.filter (fun c =>
        match c.fk with
        | none => false
        | some k => pks.contains k)).length := by
  induction children with
  | nil =>
    simp only [List.filter_nil, List.length_nil]
    clear hnd
    induction pks with
    | nil => rfl
    | cons _ tail ihp => simp [ihp]
  | cons c rest ih =>
    cases hfk : c.fk with
    | none =>
      simp only [List.filter_cons, hfk, reduceCtorEq, beq_iff_eq, ↓reduceIte]
      exact ih
    | some fk =>
      by_cases hmem : fk ∈ pks
      · have hcont : pks.contains fk = true := List.contains_iff_mem.mpr hmem
        simp only [List.filter_cons, hfk, hcont, ↓reduceIte, List.length_cons]
        rw [← ih]
        clear ih hfk hcont
        induction pks with
        | nil => cases hmem
        | cons pk tail ihp =>
          rw [List.nodup_cons] at hnd
          rcases hnd with ⟨hnotmem, hndTail⟩
          simp only [List.map_cons, List.sum_cons]
          by_cases heq : fk = pk
          · subst heq
            have htailEq :
                tail.map (fun k =>
                  ((if some fk == some k then c :: rest.filter (fun x => x.fk == some k)
                    else rest.filter (fun x => x.fk == some k)).length)) =
                tail.map (fun k => (rest.filter (fun x => x.fk == some k)).length) := by
              apply List.map_congr_left
              intro k hk
              have hne : fk ≠ k := fun h => hnotmem (h ▸ hk)
              have hbf : (some fk == some k) = false := by simp [hne]
              simp [hbf]
            simp only [beq_self_eq_true, ↓reduceIte, List.length_cons]
            rw [htailEq]
            omega
          · have hmemTail : fk ∈ tail := by
              rcases List.mem_cons.mp hmem with rfl | ht
              · exact absurd rfl heq
              · exact ht
            have hbf : (some fk == some pk) = false := by simp [heq]
            simp only [hbf, Bool.false_eq_true, ↓reduceIte]
            have hrec := ihp hndTail hmemTail
            omega
      · have hcont : pks.contains fk = false := by
          cases hv : pks.contains fk
          · rfl
          · exact absurd (List.contains_iff_mem.mp hv) hmem
        simp only [List.filter_cons, hfk, hcont, Bool.false_eq_true, ↓reduceIte]
        rw [← ih]
        congr 1
        apply List.map_congr_left
        intro k hk
        have hne : fk ≠ k := fun h => hmem (h ▸ hk)
        have hbf : (some fk == some k) = false := by simp [hne]
        simp [hbf]

-- Theorem 8: Total child conservation across any duplicate-free parent key set.
theorem groupReverseFk_child_conservation [BEq K] [LawfulBEq K]
    (pks : List K) (hnd : pks.Nodup) (children : List (ChildRow K V)) :
    (pks.map (fun k => (bucketLookup (groupReverseFk children) k).length)).sum =
      (children.filter (fun c =>
        match c.fk with
        | none => false
        | some k => pks.contains k)).length := by
  have hmap :
      pks.map (fun k => (bucketLookup (groupReverseFk children) k).length) =
      pks.map (fun k => (children.filter (fun c => c.fk == some k)).length) := by
    apply List.map_congr_left
    intro k _
    rw [bucketLookup_groupReverseFk_eq_filter, List.length_map]
  rw [hmap]
  exact sum_filter_disjoint_keys pks hnd children

-- Theorem 9: When every child references a parent in `pks`, bucket lengths sum to `children.length`.
theorem groupReverseFk_total_conservation [BEq K] [LawfulBEq K]
    (pks : List K) (hnd : pks.Nodup) (children : List (ChildRow K V))
    (hAllMatch : ∀ c ∈ children, ∃ k ∈ pks, c.fk = some k) :
    (pks.map (fun k => (bucketLookup (groupReverseFk children) k).length)).sum =
      children.length := by
  rw [groupReverseFk_child_conservation pks hnd children]
  have hfilt :
      children.filter (fun c =>
        match c.fk with
        | none => false
        | some k => pks.contains k) = children := by
    rw [List.filter_eq_self]
    intro c hc
    rcases hAllMatch c hc with ⟨k, hk, hfk⟩
    simp [hfk, hk]
  rw [hfilt]

/-! ### Part 3: Forward-FK and Reverse-O2O Attachment Soundness -/

private theorem lookupIndexed_append [BEq K] [LawfulBEq K]
    (m1 m2 : List (K × V)) (k : K) :
    lookupIndexed (m1 ++ m2) k =
      match lookupIndexed m1 k with
      | some v => some v
      | none => lookupIndexed m2 k := by
  induction m1 with
  | nil => simp [lookupIndexed]
  | cons hd rest ih =>
    rcases hd with ⟨k', v⟩
    simp only [List.cons_append, lookupIndexed]
    by_cases h : k' == k
    · simp [h]
    · simp [h, ih]

private theorem any_eq_true_iff_lookupIndexed_isSome [BEq K] [LawfulBEq K]
    (m : List (K × V)) (k : K) :
    m.any (fun kv => kv.1 == k) = true ↔ (lookupIndexed m k).isSome = true := by
  induction m with
  | nil => simp [lookupIndexed]
  | cons hd rest ih =>
    rcases hd with ⟨k', v⟩
    simp only [List.any_cons, lookupIndexed]
    by_cases h : k' == k
    · simp [h]
    · simp [h, ih]

private theorem lookupIndexed_foldl_indexFirstSeen [BEq K] [LawfulBEq K]
    (items : List (Option K × V)) (m : List (K × V)) (k : K) :
    lookupIndexed (items.foldl indexFirstSeenStep m) k =
      match lookupIndexed m k with
      | some v => some v
      | none => (items.find? (fun p => p.1 == some k)).map Prod.snd := by
  induction items generalizing m with
  | nil =>
    cases hlk : lookupIndexed m k <;> simp [hlk]
  | cons entry rest ih =>
    rcases entry with ⟨kOpt, v⟩
    simp only [List.foldl_cons, indexFirstSeenStep]
    cases kOpt with
    | none =>
      simp only [List.find?_cons]
      exact ih m
    | some k0 =>
      by_cases hany : m.any (fun kv => kv.1 == k0)
      · simp only [hany, ↓reduceIte]
        rw [ih m]
        by_cases heq : k0 = k
        · subst heq
          have hsome := (any_eq_true_iff_lookupIndexed_isSome m k0).mp hany
          cases hlk : lookupIndexed m k0 with
          | none => simp [hlk] at hsome
          | some w => simp
        · have hbf : (some k0 == some k) = false := by simp [heq]
          simp [hbf]
      · simp only [hany, Bool.false_eq_true, ↓reduceIte]
        rw [ih (m ++ [(k0, v)]), lookupIndexed_append]
        by_cases heq : k0 = k
        · subst heq
          have hnone : lookupIndexed m k0 = none := by
            cases hlk : lookupIndexed m k0 with
            | none => rfl
            | some w =>
              have ht : m.any (fun kv => kv.1 == k0) = true :=
                (any_eq_true_iff_lookupIndexed_isSome m k0).mpr (by simp [hlk])
              exact absurd ht hany
          simp [hnone, lookupIndexed]
        · have hbf : (some k0 == some k) = false := by simp [heq]
          have hbf2 : (k0 == k) = false := beq_false_of_ne heq
          cases hlk : lookupIndexed m k <;> simp [lookupIndexed, hbf, hbf2]

-- Theorem 10: `indexFirstSeen` lookup matches first-seen `setdefault` semantics identically.
theorem lookupIndexed_indexFirstSeen_eq_find [BEq K] [LawfulBEq K]
    (items : List (Option K × V)) (k : K) :
    lookupIndexed (indexFirstSeen items) k =
      (items.find? (fun p => p.1 == some k)).map Prod.snd := by
  simpa [indexFirstSeen, lookupIndexed] using lookupIndexed_foldl_indexFirstSeen items [] k

-- Theorem 11: A `None` FK on a parent always maps to `None` without matching any target.
theorem attachForwardFk_none_maps_to_none [BEq K]
    (targets : List (Option K × V)) (useToAttr : Bool) :
    attachForwardFkOne (indexFirstSeen targets) none useToAttr =
      if useToAttr then { fieldsCache := none, toAttrVal := some none }
      else { fieldsCache := some none, toAttrVal := none } := by
  cases useToAttr <;> rfl

-- Theorem 12: `to_attr` writes only `toAttrVal` and never touches `fieldsCache` (and vice versa).
theorem attachForwardFk_toAttr_isolation [BEq K]
    (index : List (K × V)) (parentFk : Option K) :
    (attachForwardFkOne index parentFk true).fieldsCache = none ∧
    (attachForwardFkOne index parentFk false).toAttrVal = none := by
  exact ⟨rfl, rfl⟩

-- Theorem 13: Missing reverse O2O caches `some none` sentinel in `fieldsCache` without failing.
theorem attachReverseO2o_missing_caches_none_sentinel [BEq K] [LawfulBEq K]
    (children : List (Option K × V)) (k : K)
    (hMissing : ∀ entry ∈ children, entry.1 ≠ some k) :
    attachReverseO2oOne (indexFirstSeen children) (some k) false =
      { fieldsCache := some none, toAttrVal := none } := by
  simp only [attachReverseO2oOne, attachForwardFkOne, lookupIndexed_indexFirstSeen_eq_find]
  have hfind : children.find? (fun p => p.1 == some k) = none := by
    rw [List.find?_eq_none]
    intro entry hmem
    simp [hMissing entry hmem]
  simp [hfind]

-- Theorem 14: Matched reverse O2O caches the first matching child cleanly.
theorem attachReverseO2o_matched_caches_child [BEq K] [LawfulBEq K]
    (children : List (Option K × V)) (k : K) (child : V)
    (hFind : children.find? (fun p => p.1 == some k) = some (some k, child)) :
    attachReverseO2oOne (indexFirstSeen children) (some k) false =
      { fieldsCache := some (some child), toAttrVal := none } := by
  simp [attachReverseO2oOne, attachForwardFkOne, lookupIndexed_indexFirstSeen_eq_find, hFind]

/-! ### Part 4: M2M Pair-Table Bucketing Order and Multiplicity -/

private theorem bucketLookup_foldl_groupM2m [BEq PK] [LawfulBEq PK] [BEq CK] [LawfulBEq CK]
    (childIdx : List (CK × V))
    (pairRows : List (Option PK × Option CK))
    (m : BucketMap PK V)
    (pid : PK) :
    bucketLookup (pairRows.foldl (groupM2mPairsStep childIdx) m) pid =
      bucketLookup m pid ++
        pairRows.filterMap (fun pair =>
          if pair.1 == some pid then
            pair.2.bind (lookupIndexed childIdx)
          else
            none) := by
  induction pairRows generalizing m with
  | nil => simp
  | cons pair rest ih =>
    rcases pair with ⟨pOpt, cOpt⟩
    simp only [List.foldl_cons, groupM2mPairsStep]
    cases pOpt with
    | none =>
      simp only [List.filterMap_cons, reduceCtorEq, beq_iff_eq, ↓reduceIte]
      exact ih m
    | some p =>
      cases cOpt with
      | none =>
        by_cases h : p = pid
        · subst h
          simp only [List.filterMap_cons, beq_self_eq_true, ↓reduceIte, Option.bind_none]
          exact ih m
        · have hbf : (some p == some pid) = false := by simp [h]
          simp only [List.filterMap_cons, hbf, Bool.false_eq_true, ↓reduceIte]
          exact ih m
      | some cid =>
        cases hlk : lookupIndexed childIdx cid with
        | none =>
          simp only [hlk]
          by_cases h : p = pid
          · subst h
            simp only [List.filterMap_cons, beq_self_eq_true, ↓reduceIte, Option.bind_some, hlk]
            exact ih m
          · have hbf : (some p == some pid) = false := by simp [h]
            simp only [List.filterMap_cons, hbf, Bool.false_eq_true, ↓reduceIte]
            exact ih m
        | some child =>
          simp only [hlk]
          by_cases h : p = pid
          · subst h
            simp only [List.filterMap_cons, beq_self_eq_true, ↓reduceIte, Option.bind_some, hlk]
            rw [ih, bucketLookup_bucketInsert_same]
            simp [List.append_assoc]
          · have hbf : (some p == some pid) = false := by simp [h]
            simp only [List.filterMap_cons, hbf, Bool.false_eq_true, ↓reduceIte]
            rw [ih, bucketLookup_bucketInsert_ne m p pid child h]

-- Theorem 15: M2M pair-table bucketing preserves exact through-row order and multiplicity.
theorem bucketLookup_groupM2mPairs_eq_filterMap [BEq PK] [LawfulBEq PK] [BEq CK] [LawfulBEq CK]
    (children : List (Option CK × V))
    (pairRows : List (Option PK × Option CK))
    (pid : PK) :
    bucketLookup (groupM2mPairs children pairRows) pid =
      pairRows.filterMap (fun pair =>
        if pair.1 == some pid then
          pair.2.bind (lookupIndexed (indexFirstSeen children))
        else
          none) := by
  simpa [groupM2mPairs, bucketLookup] using
    bucketLookup_foldl_groupM2m (indexFirstSeen children) pairRows [] pid

-- Theorem 16: Duplicate `(parent_id, child_id)` rows in explicit through tables preserve multiplicity.
theorem groupM2mPairs_preserves_duplicate_multiplicity
    [BEq PK] [LawfulBEq PK] [BEq CK] [LawfulBEq CK]
    (children : List (Option CK × V))
    (pid : PK) (cid : CK) (child : V)
    (hFound : lookupIndexed (indexFirstSeen children) cid = some child) :
    bucketLookup (groupM2mPairs children [(some pid, some cid), (some pid, some cid)]) pid =
      [child, child] := by
  rw [bucketLookup_groupM2mPairs_eq_filterMap]
  simp [hFound]

-- Theorem 17: A parent with `pk = none` receives `[]` in M2M attachment.
theorem attachM2m_none_parent_empty [BEq PK] [BEq CK]
    (children : List (Option CK × V))
    (pairRows : List (Option PK × Option CK)) :
    attachM2m [{ pk := (none : Option PK) }] children pairRows = [[]] := rfl

/-! ### Part 5: Native `QuerySet.explain()` Compilation Soundness -/

-- Theorem 18: `compileExplain` preserves the underlying SQL suffix and parameter list unchanged.
theorem compileExplain_preserves_sql_and_params
    (explainPrefix : String) (base : CompiledSql P)
    (hNonEmpty : base.emptyResultSet = false) :
    compileExplain explainPrefix base =
      some { sql := explainPrefix ++ " " ++ base.sql, params := base.params } := by
  simp [compileExplain, hNonEmpty]

-- Theorem 19: Empty-result-set plans short-circuit without emitting SQL.
theorem compileExplain_empty_short_circuit
    (explainPrefix : String) (base : CompiledSql P)
    (hEmpty : base.emptyResultSet = true) :
    compileExplain explainPrefix base = none := by
  simp [compileExplain, hEmpty]

-- Theorem 20: Empty option names and SQL comment injection (`--`) are rejected before execution.
theorem validateExplainOptions_rejects_empty_and_comment :
    isValidExplainOptionName "" = false ∧
    isValidExplainOptionName "option--" = false ∧
    isValidExplainOptionName "SUMMARY true) SELECT 1; --" = false := by
  decide

#print axioms extractUniqueNonNull_mem_iff
#print axioms extractUniqueNonNull_nodup
#print axioms extractUniqueNonNull_sublist_filterMap
#print axioms extractUniqueNonNull_snoc_preserves_first_seen
#print axioms bucketLookup_groupReverseFk_eq_filter
#print axioms attachReverseFk_none_parent_empty
#print axioms attachReverseFk_unmatched_parent_empty
#print axioms groupReverseFk_child_conservation
#print axioms groupReverseFk_total_conservation
#print axioms lookupIndexed_indexFirstSeen_eq_find
#print axioms attachForwardFk_none_maps_to_none
#print axioms attachForwardFk_toAttr_isolation
#print axioms attachReverseO2o_missing_caches_none_sentinel
#print axioms attachReverseO2o_matched_caches_child
#print axioms bucketLookup_groupM2mPairs_eq_filterMap
#print axioms groupM2mPairs_preserves_duplicate_multiplicity
#print axioms attachM2m_none_parent_empty
#print axioms compileExplain_preserves_sql_and_params
#print axioms compileExplain_empty_short_circuit
#print axioms validateExplainOptions_rejects_empty_and_comment

end Stochelo.FastPrefetch
