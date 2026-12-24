import Stochelo.RustFilterBuilder

namespace Stochelo

/-!
# Rust Filter Builder Machine-Checked Proofs (`RustFilterBuilderProofs.lean`)

27 machine-checked theorems covering Rust schema metadata and Q-tree filter compilation invariants (complete proofs,
standard axioms only):
1.  `compileAtomRust_equiv_bridge_3vl`
2.  `compileAtomRust_equiv_bridge_guarded_3vl`
3.  `compileQRust_equiv_bridge_3vl`
4.  `compileQRust_equiv_bridge_guarded_3vl`
5.  `compileQRust_empty_q_is_noop`
6.  `compileQRust_xor_forces_fallback`
7.  `compileQRust_unsupported_child_forces_fallback`
8.  `compileQRust_negated_q_matches_3vl_not`
9.  `compileQRust_double_negation_involutive`
10. `compileQRust_demorgan_or_3vl`
11. `compileQRust_demorgan_and_3vl`
12. `applyTopFilterRust_negate_equiv_negated_q`
13. `buildHopChain_valid_order`
14. `attachHopsIdempotent_noop_when_all_present`
15. `attachHopsIdempotent_preserves_distinct_keys`
16. `attachHopsIdempotent_preserves_valid_order`
17. `multiHop_nullable_ancestor_propagates_left_outer`
18. `fk_related_field_disambiguation_blocks_shadowed_lookup`
19. `stdLookup_bits_pairwise_disjoint`
20. `stdLookup_mask_membership_exact`
21. `custom_class_lookup_registration_forces_fallback_and_stale`
22. `instance_lookup_forces_fallback`
23. `validated_fast_lookup_matches_live`
24. `empty_in_short_circuit_always_false`
25. `negated_empty_in_always_true`
26. `range_equiv_gte_and_lte_3vl`
27. `negated_range_null_guarded_retains_null`
-/

/-! ### Part 1: Recursive Rust `Q` Tree Compilation & 3VL Equivalence -/

-- Theorem 1: Rust atom canonicalization (`exact none` -> `isnull true`, empty/all-NULL `in` -> `alwaysFalse`)
-- preserves exact 3VL semantics of `bridge.py` for every row and value.
theorem compileAtomRust_equiv_bridge_3vl
    (row : Option String → String → Val) (a : W11Atom) :
    evalW11Ast row (compileAtomRust a) = evalW11Ast row (compileAtomBridge a) := by
  rcases a with ⟨jk, col, lk⟩
  unfold compileAtomRust compileAtomBridge
  cases lk with
  | exact opt =>
    cases opt with
    | none => simp [evalW11Ast, evalW11Lookup]
    | some _ => rfl
  | inList vs =>
    dsimp only
    cases hEmp : (vs.filterMap id).isEmpty with
    | true => simp [evalW11Ast, evalW11Lookup, hEmp]
    | false => simp [evalW11Ast]
  | isnull _ => rfl
  | gt _ => rfl
  | gte _ => rfl
  | lt _ => rfl
  | lte _ => rfl
  | range _ _ => rfl
  | iexact _ => rfl
  | contains _ => rfl
  | icontains _ => rfl
  | startswith _ => rfl
  | istartswith _ => rfl
  | endswith _ => rfl
  | iendswith _ => rfl

-- Theorem 2: Rust atom canonicalization preserves 3VL NULL-guarded evaluation under negation as well.
theorem compileAtomRust_equiv_bridge_guarded_3vl
    (row : Option String → String → Val) (a : W11Atom) (underNegation : Bool) :
    evalW11AstGuarded row underNegation (compileAtomRust a) =
      evalW11AstGuarded row underNegation (compileAtomBridge a) := by
  rcases a with ⟨jk, col, lk⟩
  unfold compileAtomRust compileAtomBridge
  cases lk with
  | exact opt =>
    cases opt with
    | none => simp [evalW11AstGuarded, evalW11AtomGuarded, W11LookupVal.canReturnUnknown, evalW11Lookup]
    | some _ => rfl
  | inList vs =>
    dsimp only
    cases hEmp : (vs.filterMap id).isEmpty with
    | true =>
      simp [evalW11AstGuarded, evalW11AtomGuarded, W11LookupVal.canReturnUnknown, evalW11Lookup, hEmp]
    | false => simp [evalW11AstGuarded]
  | isnull _ => rfl
  | gt _ => rfl
  | gte _ => rfl
  | lt _ => rfl
  | lte _ => rfl
  | range _ _ => rfl
  | iexact _ => rfl
  | contains _ => rfl
  | icontains _ => rfl
  | startswith _ => rfl
  | istartswith _ => rfl
  | endswith _ => rfl
  | iendswith _ => rfl

private inductive ListRel (R : α → β → Prop) : List α → List β → Prop where
  | nil : ListRel R [] []
  | cons {a b xs ys} : R a b → ListRel R xs ys → ListRel R (a :: xs) (b :: ys)

private theorem ListRel.imp {R S : α → β → Prop} (h : ∀ a b, R a b → S a b)
    {xs : List α} {ys : List β} (hl : ListRel R xs ys) : ListRel S xs ys := by
  induction hl with
  | nil => exact .nil
  | cons hHead _ ih => exact .cons (h _ _ hHead) ih

private theorem foldl_ast_eval_congr
    (evalFn : W11FilterAst → TriBool)
    (hAnd : ∀ a b, evalFn (.and a b) = TriBool.and (evalFn a) (evalFn b))
    (hOr : ∀ a b, evalFn (.or a b) = TriBool.or (evalFn a) (evalFn b))
    (isOr : Bool)
    (acc1 acc2 : W11FilterAst) (xs ys : List W11FilterAst)
    (hAcc : evalFn acc1 = evalFn acc2)
    (hList : ListRel (fun x y => evalFn x = evalFn y) xs ys) :
    evalFn (xs.foldl (fun a b => if isOr then .or a b else .and a b) acc1) =
      evalFn (ys.foldl (fun a b => if isOr then .or a b else .and a b) acc2) := by
  induction hList generalizing acc1 acc2 with
  | nil => exact hAcc
  | cons hHead _ ih =>
    simp only [List.foldl_cons]
    apply ih
    cases isOr with
    | false => simp [hAnd, hAcc, hHead]
    | true => simp [hOr, hAcc, hHead]

private theorem foldW11Asts_eval_congr
    (evalFn : W11FilterAst → TriBool)
    (hAnd : ∀ a b, evalFn (.and a b) = TriBool.and (evalFn a) (evalFn b))
    (hOr : ∀ a b, evalFn (.or a b) = TriBool.or (evalFn a) (evalFn b))
    (isOr : Bool)
    (xs ys : List W11FilterAst)
    (hList : ListRel (fun x y => evalFn x = evalFn y) xs ys) :
    match foldW11Asts isOr xs, foldW11Asts isOr ys with
    | none, none => True
    | some a, some b => evalFn a = evalFn b
    | _, _ => False := by
  cases hList with
  | nil => trivial
  | cons hHead hTail =>
    simp only [foldW11Asts]
    exact foldl_ast_eval_congr evalFn hAnd hOr isOr _ _ _ _ hHead hTail

private def QResEquiv
    (row : Option String → String → Val) : W11QResult → W11QResult → Prop
  | .fallback, .fallback => True
  | .empty, .empty => True
  | .node a, .node b =>
    evalW11Ast row a = evalW11Ast row b ∧
    (∀ u, evalW11AstGuarded row u a = evalW11AstGuarded row u b)
  | _, _ => False

private def QListResEquiv
    (row : Option String → String → Val) :
    Option (List W11FilterAst) → Option (List W11FilterAst) → Prop
  | none, none => True
  | some xs, some ys =>
    ListRel
      (fun a b =>
        evalW11Ast row a = evalW11Ast row b ∧
        (∀ u, evalW11AstGuarded row u a = evalW11AstGuarded row u b))
      xs ys
  | _, _ => False

private theorem combine_group_res_equiv
    (row : Option String → String → Val)
    (isOr negated : Bool)
    (rList bList : Option (List W11FilterAst))
    (hList : QListResEquiv row rList bList) :
    QResEquiv row (finalizeQGroup isOr negated rList) (finalizeQGroup isOr negated bList) := by
  cases rList with
  | none =>
    cases bList with
    | none => trivial
    | some _ => exact False.elim hList
  | some xs =>
    cases bList with
    | none => exact False.elim hList
    | some ys =>
      have hPlain : ListRel (fun a b => evalW11Ast row a = evalW11Ast row b) xs ys :=
        ListRel.imp (fun _ _ h => h.1) hList
      have hFoldPlain :=
        foldW11Asts_eval_congr (evalW11Ast row) (fun _ _ => rfl) (fun _ _ => rfl) isOr xs ys hPlain
      simp only [finalizeQGroup]
      cases hFX : foldW11Asts isOr xs with
      | none =>
        cases hFY : foldW11Asts isOr ys with
        | none => trivial
        | some _ => rw [hFX, hFY] at hFoldPlain; exact False.elim hFoldPlain
      | some fx =>
        cases hFY : foldW11Asts isOr ys with
        | none => rw [hFX, hFY] at hFoldPlain; exact False.elim hFoldPlain
        | some fy =>
          rw [hFX, hFY] at hFoldPlain
          have hFoldGuarded : ∀ u, evalW11AstGuarded row u fx = evalW11AstGuarded row u fy := by
            intro u
            have hGu : ListRel (fun a b => evalW11AstGuarded row u a = evalW11AstGuarded row u b) xs ys :=
              ListRel.imp (fun _ _ h => h.2 u) hList
            have hFg :=
              foldW11Asts_eval_congr (evalW11AstGuarded row u) (fun _ _ => rfl) (fun _ _ => rfl) isOr xs ys hGu
            rw [hFX, hFY] at hFg
            exact hFg
          cases negated with
          | false =>
            simp only [Bool.false_eq_true, ↓reduceIte, QResEquiv]
            exact ⟨hFoldPlain, hFoldGuarded⟩
          | true =>
            simp only [↓reduceIte, QResEquiv]
            refine ⟨by simp [evalW11Ast, hFoldPlain], fun u => ?_⟩
            simp [evalW11AstGuarded, hFoldGuarded true]

mutual
  private theorem compileQRust_equiv_bridge_node
      (row : Option String → String → Val) (q : W11QNode) :
      QResEquiv row (compileQRust q) (compileQBridge q) := by
    match q with
    | .leaf a =>
      simp only [compileQRust, compileQBridge, QResEquiv]
      exact ⟨compileAtomRust_equiv_bridge_3vl row a,
             fun u => compileAtomRust_equiv_bridge_guarded_3vl row a u⟩
    | .unsupported => trivial
    | .group .xor _ _ => trivial
    | .group .and negated children =>
      have hList := compileQRust_equiv_bridge_list row children
      simpa only [compileQRust, compileQBridge] using
        combine_group_res_equiv row false negated (compileQListRust children) (compileQListBridge children) hList
    | .group .or negated children =>
      have hList := compileQRust_equiv_bridge_list row children
      simpa only [compileQRust, compileQBridge] using
        combine_group_res_equiv row true negated (compileQListRust children) (compileQListBridge children) hList
  termination_by sizeOf q

  private theorem compileQRust_equiv_bridge_list
      (row : Option String → String → Val) (qs : List W11QNode) :
      QListResEquiv row (compileQListRust qs) (compileQListBridge qs) := by
    match qs with
    | [] => exact .nil
    | c :: cs =>
      have hHead := compileQRust_equiv_bridge_node row c
      have hTail := compileQRust_equiv_bridge_list row cs
      simp only [compileQListRust, compileQListBridge]
      cases hCR : compileQRust c <;> cases hCB : compileQBridge c
      · trivial
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · exact hTail
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · rw [hCR, hCB] at hHead; exact False.elim hHead
      · rename_i aR aB
        rw [hCR, hCB] at hHead
        cases hTR : compileQListRust cs <;> cases hTB : compileQListBridge cs
        · trivial
        · rw [hTR, hTB] at hTail; exact False.elim hTail
        · rw [hTR, hTB] at hTail; exact False.elim hTail
        · rw [hTR, hTB] at hTail
          exact .cons hHead hTail
  termination_by sizeOf qs
end

-- Theorem 3: Recursive Rust `Q` compilation agrees with `bridge.py` on 3VL truth value for all rows.
theorem compileQRust_equiv_bridge_3vl
    (row : Option String → String → Val) (q : W11QNode) (astR astB : W11FilterAst)
    (hR : compileQRust q = .node astR)
    (hB : compileQBridge q = .node astB) :
    evalW11Ast row astR = evalW11Ast row astB := by
  have h := compileQRust_equiv_bridge_node row q
  rw [hR, hB] at h
  exact h.1

-- Theorem 4: Recursive Rust `Q` compilation agrees with `bridge.py` under Django's 3VL NULL guard.
theorem compileQRust_equiv_bridge_guarded_3vl
    (row : Option String → String → Val) (q : W11QNode) (astR astB : W11FilterAst)
    (underNegation : Bool)
    (hR : compileQRust q = .node astR)
    (hB : compileQBridge q = .node astB) :
    evalW11AstGuarded row underNegation astR = evalW11AstGuarded row underNegation astB := by
  have h := compileQRust_equiv_bridge_node row q
  rw [hR, hB] at h
  exact h.2 underNegation

-- Theorem 5: Empty `Q()` and `~Q()` compile to `.empty` (no-op) for both `AND` and `OR`.
theorem compileQRust_empty_q_is_noop (negated : Bool) :
    compileQRust (.group .and negated []) = .empty ∧
    compileQRust (.group .or negated []) = .empty := by
  constructor <;> rfl

-- Theorem 6: `Q` with `XOR` connector always forces fallback.
theorem compileQRust_xor_forces_fallback (negated : Bool) (children : List W11QNode) :
    compileQRust (.group .xor negated children) = .fallback := by
  rfl

-- Theorem 7: Any `Q` group containing an unsupported child (`F`, `Subquery`, `Exists`) forces fallback.
theorem compileQRust_unsupported_child_forces_fallback
    (conn : W11Connector) (negated : Bool) (prefixChildren suffixChildren : List W11QNode) :
    compileQRust (.group conn negated (prefixChildren ++ (.unsupported :: suffixChildren))) = .fallback := by
  have hList : compileQListRust (prefixChildren ++ (.unsupported :: suffixChildren)) = none := by
    induction prefixChildren with
    | nil => rfl
    | cons c cs ih =>
      simp only [List.cons_append, compileQListRust]
      cases compileQRust c with
      | fallback => rfl
      | empty => exact ih
      | node ast => simp [ih]
  cases conn with
  | xor => rfl
  | and => simp [compileQRust, finalizeQGroup, hList]
  | or => simp [compileQRust, finalizeQGroup, hList]

-- Theorem 8: A negated single-child `Q` evaluates to `TriBool.not` of its child under 3VL.
theorem compileQRust_negated_q_matches_3vl_not
    (row : Option String → String → Val) (child : W11QNode) (ast : W11FilterAst)
    (hChild : compileQRust child = .node ast) :
    ∃ out, compileQRust (.group .and true [child]) = .node out ∧
      evalW11Ast row out = TriBool.not (evalW11Ast row ast) := by
  refine ⟨.not ast, ?_, rfl⟩
  simp [compileQRust, compileQListRust, finalizeQGroup, hChild, foldW11Asts]

-- Theorem 9: Double negation `~~Q(child)` is involutive under 3VL.
theorem compileQRust_double_negation_involutive
    (row : Option String → String → Val) (child : W11QNode) (ast : W11FilterAst)
    (hChild : compileQRust child = .node ast) :
    ∃ out, compileQRust (.group .and true [.group .and true [child]]) = .node out ∧
      evalW11Ast row out = evalW11Ast row ast := by
  refine ⟨.not (.not ast), ?_, ?_⟩
  · simp [compileQRust, compileQListRust, finalizeQGroup, hChild, foldW11Asts]
  · simp only [evalW11Ast]
    cases evalW11Ast row ast <;> rfl

-- Theorem 10: De Morgan's law for `~(Q(a) | Q(b))` = `~Q(a) & ~Q(b)` under 3VL.
theorem compileQRust_demorgan_or_3vl
    (row : Option String → String → Val) (a b : W11QNode) (astA astB : W11FilterAst)
    (hA : compileQRust a = .node astA) (hB : compileQRust b = .node astB) :
    ∃ out1 out2,
      compileQRust (.group .or true [a, b]) = .node out1 ∧
      compileQRust (.group .and false [.group .and true [a], .group .and true [b]]) = .node out2 ∧
      evalW11Ast row out1 = evalW11Ast row out2 := by
  refine ⟨.not (.or astA astB), .and (.not astA) (.not astB), ?_, ?_, ?_⟩
  · simp [compileQRust, compileQListRust, finalizeQGroup, hA, hB, foldW11Asts]
  · simp [compileQRust, compileQListRust, finalizeQGroup, hA, hB, foldW11Asts]
  · simp only [evalW11Ast]
    cases evalW11Ast row astA <;> cases evalW11Ast row astB <;> rfl

-- Theorem 11: De Morgan's law for `~(Q(a) & Q(b))` = `~Q(a) | ~Q(b)` under 3VL.
theorem compileQRust_demorgan_and_3vl
    (row : Option String → String → Val) (a b : W11QNode) (astA astB : W11FilterAst)
    (hA : compileQRust a = .node astA) (hB : compileQRust b = .node astB) :
    ∃ out1 out2,
      compileQRust (.group .and true [a, b]) = .node out1 ∧
      compileQRust (.group .or false [.group .and true [a], .group .and true [b]]) = .node out2 ∧
      evalW11Ast row out1 = evalW11Ast row out2 := by
  refine ⟨.not (.and astA astB), .or (.not astA) (.not astB), ?_, ?_, ?_⟩
  · simp [compileQRust, compileQListRust, finalizeQGroup, hA, hB, foldW11Asts]
  · simp [compileQRust, compileQListRust, finalizeQGroup, hA, hB, foldW11Asts]
  · simp only [evalW11Ast]
    cases evalW11Ast row astA <;> cases evalW11Ast row astB <;> rfl

-- Theorem 12: Top-level `exclude(q)` (`outerNegate = true`) matches `filter(~q)`.
theorem applyTopFilterRust_negate_equiv_negated_q (q : W11QNode) :
    applyTopFilterRust q true = applyTopFilterRust (.group .and true [q]) false := by
  unfold applyTopFilterRust
  cases h : compileQRust q with
  | fallback => simp [compileQRust, compileQListRust, finalizeQGroup, h]
  | empty => simp [compileQRust, compileQListRust, finalizeQGroup, h, foldW11Asts]
  | node ast => simp [compileQRust, compileQListRust, finalizeQGroup, h, foldW11Asts]

/-! ### Part 2: Multi-Hop Forward-FK Chain Resolution & Idempotent Join Attachment -/

private theorem buildHopChainAux_valid
    (seen : List String) (curParent : Option String) (hops : List (String × Bool))
    (hParent : match curParent with | none => True | some p => p ∈ seen) :
    ParentBeforeChildFrom seen (buildHopChainAux curParent hops) := by
  induction hops generalizing seen curParent with
  | nil => trivial
  | cons h rest ih =>
    rcases h with ⟨seg, nullable⟩
    simp only [buildHopChainAux, ParentBeforeChildFrom]
    refine ⟨hParent, ?_⟩
    apply ih
    exact List.mem_cons_self

-- Theorem 13: Any multi-hop forward-FK chain has every parent join strictly before its child join.
theorem buildHopChain_valid_order (hops : List (String × Bool)) :
    ValidJoinOrder (buildHopChain hops) :=
  buildHopChainAux_valid [] none hops trivial

-- Theorem 14: When all required hop keys are already present on `existing`, `attachHopsIdempotent` is a no-op.
theorem attachHopsIdempotent_noop_when_all_present
    (existing hops : List W11JoinSpec)
    (hAll : hops.all (fun h => hasJoinKey existing h.joinKey) = true) :
    attachHopsIdempotent existing hops = existing := by
  induction hops with
  | nil => rfl
  | cons h rest ih =>
    simp only [List.all_cons, Bool.and_eq_true] at hAll
    rcases hAll with ⟨hHead, hRest⟩
    unfold attachHopsIdempotent
    simp only [List.foldl_cons, hHead, ↓reduceIte]
    exact ih hRest

private theorem hasJoinKey_iff_mem_map (joins : List W11JoinSpec) (k : String) :
    hasJoinKey joins k = true ↔ k ∈ joins.map W11JoinSpec.joinKey := by
  unfold hasJoinKey
  simp [List.any_eq_true, List.mem_map]

private theorem attachOne_preserves_distinct (acc : List W11JoinSpec) (h : W11JoinSpec)
    (hDist : joinKeysDistinct acc) :
    joinKeysDistinct (if hasJoinKey acc h.joinKey then acc else acc ++ [h]) := by
  cases hHas : hasJoinKey acc h.joinKey with
  | true => exact hDist
  | false =>
    simp only [Bool.false_eq_true, ↓reduceIte]
    unfold joinKeysDistinct at *
    rw [List.map_append, List.map_singleton]
    rw [List.nodup_append]
    refine ⟨hDist, by simp, ?_⟩
    intro a ha b hb
    simp only [List.mem_singleton] at hb
    subst hb
    intro hEq
    subst hEq
    have hTrue : hasJoinKey acc h.joinKey = true := (hasJoinKey_iff_mem_map acc h.joinKey).2 ha
    rw [hTrue] at hHas
    exact Bool.false_ne_true hHas.symm

-- Theorem 15: `attachHopsIdempotent` never introduces duplicate join keys.
theorem attachHopsIdempotent_preserves_distinct_keys
    (existing hops : List W11JoinSpec)
    (hDist : joinKeysDistinct existing) :
    joinKeysDistinct (attachHopsIdempotent existing hops) := by
  unfold attachHopsIdempotent
  induction hops generalizing existing with
  | nil => exact hDist
  | cons h rest ih =>
    simp only [List.foldl_cons]
    exact ih _ (attachOne_preserves_distinct existing h hDist)

private theorem parentBeforeChildFrom_mono
    (s1 s2 : List String) (joins : List W11JoinSpec)
    (hSub : ∀ x, x ∈ s1 → x ∈ s2)
    (hOrd : ParentBeforeChildFrom s1 joins) :
    ParentBeforeChildFrom s2 joins := by
  induction joins generalizing s1 s2 with
  | nil => trivial
  | cons j rest ih =>
    rcases hOrd with ⟨hHead, hTail⟩
    refine ⟨?_, ih (j.joinKey :: s1) (j.joinKey :: s2) ?_ hTail⟩
    · cases hP : j.parentJoinKey with
      | none => trivial
      | some p =>
        rw [hP] at hHead
        exact hSub p hHead
    · intro x hx
      cases List.mem_cons.1 hx with
      | inl hEq => exact hEq ▸ List.mem_cons_self
      | inr hIn => exact List.mem_cons_of_mem _ (hSub x hIn)

private theorem parentBeforeChildFrom_append_one
    (seen : List String) (joins : List W11JoinSpec) (h : W11JoinSpec)
    (hOrd : ParentBeforeChildFrom seen joins)
    (hParent : match h.parentJoinKey with
               | none => True
               | some p => p ∈ seen ∨ p ∈ joins.map W11JoinSpec.joinKey) :
    ParentBeforeChildFrom seen (joins ++ [h]) := by
  induction joins generalizing seen with
  | nil =>
    simp only [List.nil_append, ParentBeforeChildFrom]
    refine ⟨?_, trivial⟩
    cases hP : h.parentJoinKey with
    | none => trivial
    | some p =>
      rw [hP] at hParent
      cases hParent with
      | inl hIn => exact hIn
      | inr hIn => simp at hIn
  | cons j rest ih =>
    rcases hOrd with ⟨hHead, hTail⟩
    simp only [List.cons_append, ParentBeforeChildFrom]
    refine ⟨hHead, ih (j.joinKey :: seen) hTail ?_⟩
    cases hP : h.parentJoinKey with
    | none => trivial
    | some p =>
      rw [hP] at hParent
      cases hParent with
      | inl hIn => exact Or.inl (List.mem_cons_of_mem _ hIn)
      | inr hIn =>
        simp only [List.map_cons, List.mem_cons] at hIn
        cases hIn with
        | inl hEq => exact Or.inl (hEq ▸ List.mem_cons_self)
        | inr hRest => exact Or.inr hRest

-- Theorem 16: Appending a valid multi-hop chain idempotently onto existing joins preserves parent-before-child ordering.
theorem attachHopsIdempotent_preserves_valid_order
    (existing hops : List W11JoinSpec)
    (hEx : ValidJoinOrder existing)
    (hHops : ParentBeforeChildFrom (existing.map W11JoinSpec.joinKey) hops) :
    ValidJoinOrder (attachHopsIdempotent existing hops) := by
  unfold attachHopsIdempotent ValidJoinOrder at *
  induction hops generalizing existing with
  | nil => exact hEx
  | cons h rest ih =>
    rcases hHops with ⟨hHead, hTail⟩
    simp only [List.foldl_cons]
    cases hHas : hasJoinKey existing h.joinKey with
    | true =>
      have hMem : h.joinKey ∈ existing.map W11JoinSpec.joinKey :=
        (hasJoinKey_iff_mem_map existing h.joinKey).1 hHas
      have hTail' : ParentBeforeChildFrom (existing.map W11JoinSpec.joinKey) rest :=
        parentBeforeChildFrom_mono (h.joinKey :: existing.map W11JoinSpec.joinKey)
          (existing.map W11JoinSpec.joinKey) rest
          (fun x hx => by
            cases List.mem_cons.1 hx with
            | inl hEq => exact hEq ▸ hMem
            | inr hIn => exact hIn)
          hTail
      exact ih existing hEx hTail'
    | false =>
      have hNextEx : ParentBeforeChildFrom [] (existing ++ [h]) :=
        parentBeforeChildFrom_append_one [] existing h hEx (by
          cases hP : h.parentJoinKey with
          | none => trivial
          | some p =>
            rw [hP] at hHead
            exact Or.inr hHead)
      have hTail' : ParentBeforeChildFrom ((existing ++ [h]).map W11JoinSpec.joinKey) rest :=
        parentBeforeChildFrom_mono (h.joinKey :: existing.map W11JoinSpec.joinKey)
          ((existing ++ [h]).map W11JoinSpec.joinKey) rest
          (fun x hx => by
            rw [List.map_append, List.map_singleton, List.mem_append, List.mem_singleton]
            cases List.mem_cons.1 hx with
            | inl hEq => exact Or.inr hEq
            | inr hIn => exact Or.inl hIn)
          hTail
      exact ih (existing ++ [h]) hNextEx hTail'

-- Theorem 17: Once any ancestor hop is `LEFT OUTER` (or nullable), every descendant hop in a non-strict chain resolves to `LEFT OUTER`.
theorem multiHop_nullable_ancestor_propagates_left_outer
    (rest : List Bool) :
    ∀ k ∈ resolveNonStrictChainKinds true rest, k = W11JoinKind.leftOuter := by
  induction rest with
  | nil => intro k hk; simp [resolveNonStrictChainKinds] at hk
  | cons fn tail ih =>
    intro k hk
    simp only [resolveNonStrictChainKinds, Bool.true_or, ↓reduceIte, List.mem_cons] at hk
    cases hk with
    | inl hEq => exact hEq
    | inr hIn => exact ih k hIn

-- Theorem 18: If `penult` is a forward-FK relation name and `last` exists on the related model,
-- Option B blocks misinterpreting `penult__last` as a lookup on the FK field.
theorem fk_related_field_disambiguation_blocks_shadowed_lookup
    (relatedFieldNames : List String) (lastSeg : String)
    (hExists : relatedFieldNames.contains lastSeg = true) :
    optionBAllowsLookupOnField true relatedFieldNames lastSeg = false := by
  unfold optionBAllowsLookupOnField
  rw [hExists]
  rfl

/-! ### Part 3: 15-Lookup Bitmask & Class-Lookup Identity Cache Soundness -/

-- Theorem 19: Distinct standard lookups occupy strictly disjoint bit positions in `std_lookup_mask`.
theorem stdLookup_bits_pairwise_disjoint (lk1 lk2 : W11StdLookup) (hNe : lk1 ≠ lk2) :
    (lk1.bit &&& lk2.bit) = 0 := by
  cases lk1 <;> cases lk2 <;> first | exact absurd rfl hNe | decide

private theorem nat_and_or_absorb (a b : Nat) : ((a ||| b) &&& b) = b := by
  apply Nat.eq_of_testBit_eq
  intro i
  simp only [Nat.testBit_and, Nat.testBit_or]
  cases a.testBit i <;> cases b.testBit i <;> rfl

private theorem foldl_or_bit_test (allowed : W11StdLookup → Bool)
    (lks : List W11StdLookup) (acc : Nat) (target : W11StdLookup) :
    ((lks.foldl (fun a lk => if allowed lk then a ||| lk.bit else a) acc) &&& target.bit) =
      if (lks.contains target && allowed target) then target.bit else (acc &&& target.bit) := by
  induction lks generalizing acc with
  | nil => simp
  | cons h rest ih =>
    simp only [List.foldl_cons, List.contains_cons]
    rw [ih]
    by_cases hEq : h = target
    · subst hEq
      cases hAll : allowed h with
      | false =>
        simp
      | true =>
        simp only [↓reduceIte, beq_self_eq_true, Bool.true_or, Bool.true_and]
        cases hInRest : rest.contains h with
        | true => simp
        | false =>
          simp only [Bool.false_and, Bool.false_eq_true, ↓reduceIte]
          exact nat_and_or_absorb acc h.bit
    · have hBeq : (target == h) = false := beq_false_of_ne (Ne.symm hEq)
      have hDisj : (h.bit &&& target.bit) = 0 := stdLookup_bits_pairwise_disjoint h target hEq
      simp only [hBeq, Bool.false_or]
      cases hAllowH : allowed h with
      | false => simp
      | true =>
        simp only [↓reduceIte]
        have hStep : ((acc ||| h.bit) &&& target.bit) = (acc &&& target.bit) := by
          rw [Nat.and_or_distrib_right, hDisj, Nat.or_zero]
        rw [hStep]

-- Theorem 20: Bitmask membership in `buildStdLookupMask` is exact for all 15 standard lookups.
theorem stdLookup_mask_membership_exact
    (allowed : W11StdLookup → Bool) (lk : W11StdLookup) :
    lookupAllowedByMask (buildStdLookupMask allowed) lk = allowed lk := by
  unfold lookupAllowedByMask buildStdLookupMask
  rw [foldl_or_bit_test]
  have hIn :
      ([ W11StdLookup.exact, .isnull, .inList, .gt, .gte, .lt, .lte, .range,
         .iexact, .contains, .icontains, .startswith, .istartswith, .endswith, .iendswith ].contains lk) = true := by
    cases lk <;> decide
  have hBitNz : lk.bit ≠ 0 := by
    cases lk <;> decide
  simp only [hIn, Bool.true_and, Nat.zero_and]
  cases hA : allowed lk with
  | true =>
    simp [hBitNz]
  | false =>
    rfl

-- Theorem 21: Registering or unregistering a class lookup changes `currentClassLookupsId`,
-- forcing `validateFastLookup` to reject (fallback) AND set `markStale = true`.
theorem custom_class_lookup_registration_forces_fallback_and_stale
    (cache : W11FieldLookupCache) (currentId : Nat) (lk : W11StdLookup)
    (hHasFn : cache.hasClassLookupsFn = true)
    (hDiff : currentId ≠ cache.expectedClassLookupsId) :
    validateFastLookup cache currentId false lk = { accepted := false, markStale := true } := by
  unfold validateFastLookup
  have hBne : (currentId != cache.expectedClassLookupsId) = true := by
    simp [hDiff]
  simp [hHasFn, hBne]

-- Theorem 22: Any `instance_lookups` entry on a field forces immediate fallback.
theorem instance_lookup_forces_fallback
    (cache : W11FieldLookupCache) (currentId : Nat) (lk : W11StdLookup) :
    (validateFastLookup cache currentId true lk).accepted = false := by
  unfold validateFastLookup
  cases cache.hasClassLookupsFn <;> rfl

-- Theorem 23: Whenever `validateFastLookup` accepts a lookup on a consistent cache,
-- the live lookup table also accepts that exact standard lookup.
theorem validated_fast_lookup_matches_live
    (liveAllowed : Nat → W11StdLookup → Bool)
    (cache : W11FieldLookupCache) (currentId : Nat) (hasInst : Bool) (lk : W11StdLookup)
    (hCons : FieldCacheConsistent liveAllowed cache)
    (hAcc : (validateFastLookup cache currentId hasInst lk).accepted = true) :
    hasInst = false ∧ currentId = cache.expectedClassLookupsId ∧ liveAllowed currentId lk = true := by
  unfold validateFastLookup at hAcc
  cases hFn : cache.hasClassLookupsFn with
  | false => simp [hFn] at hAcc
  | true =>
    cases hasInst with
    | true => simp [hFn] at hAcc
    | false =>
      simp only [hFn, Bool.not_true, Bool.false_eq_true, ↓reduceIte] at hAcc
      by_cases hEq : currentId = cache.expectedClassLookupsId
      · subst hEq
        simp only [bne_self_eq_false, Bool.false_eq_true, ↓reduceIte] at hAcc
        rw [hCons, stdLookup_mask_membership_exact] at hAcc
        exact ⟨rfl, rfl, hAcc⟩
      · have hBne : (currentId != cache.expectedClassLookupsId) = true := by simp [hEq]
        simp [hBne] at hAcc

/-! ### Part 4: Empty `__in` Short-Circuit & `range` Decomposition Soundness -/

-- Theorem 24: Empty or all-NULL `in` evaluates to `AlwaysFalse` (`.f`) for every value (including `Val.null`).
theorem empty_in_short_circuit_always_false
    (colVal : Val) (vs : List (Option Val))
    (hEmpty : (vs.filterMap id).isEmpty = true) :
    evalW11Lookup colVal (.inList vs) = .f := by
  simp [evalW11Lookup, hEmpty]

-- Theorem 25: Negated empty or all-NULL `in` evaluates to `AlwaysTrue` (`.t`) for every value (including `Val.null`).
theorem negated_empty_in_always_true
    (colVal : Val) (vs : List (Option Val))
    (hEmpty : (vs.filterMap id).isEmpty = true) :
    TriBool.not (evalW11AtomGuarded colVal (.inList vs) true) = .t := by
  simp [evalW11AtomGuarded, W11LookupVal.canReturnUnknown, evalW11Lookup, hEmpty, TriBool.not]

-- Theorem 26: `range (lo, hi)` (`BETWEEN`) equals `TriBool.and (col >= lo) (col <= hi)` under 3VL.
theorem range_equiv_gte_and_lte_3vl (colVal lo hi : Val) :
    evalW11Lookup colVal (.range lo hi) =
      TriBool.and (evalW11Lookup colVal (.gte lo)) (evalW11Lookup colVal (.lte hi)) := by
  rfl

-- Theorem 27: Under negation (`exclude(col__range=(lo, hi))` / `~Q(col__range=(lo, hi))`),
-- the 3VL NULL-guarded SQL expression evaluates to `TriBool.t` on `Val.null` (retaining NULL rows).
theorem negated_range_null_guarded_retains_null (lo hi : Val) :
    TriBool.not (evalW11AtomGuarded .null (.range lo hi) true) = .t := by
  simp [evalW11AtomGuarded, W11LookupVal.canReturnUnknown, evalW11Lookup,
        Val.sqlGte, Val.sqlLte, TriBool.and, TriBool.ofBool, TriBool.not]

#print axioms compileAtomRust_equiv_bridge_3vl
#print axioms compileAtomRust_equiv_bridge_guarded_3vl
#print axioms compileQRust_equiv_bridge_3vl
#print axioms compileQRust_equiv_bridge_guarded_3vl
#print axioms compileQRust_empty_q_is_noop
#print axioms compileQRust_xor_forces_fallback
#print axioms compileQRust_unsupported_child_forces_fallback
#print axioms compileQRust_negated_q_matches_3vl_not
#print axioms compileQRust_double_negation_involutive
#print axioms compileQRust_demorgan_or_3vl
#print axioms compileQRust_demorgan_and_3vl
#print axioms applyTopFilterRust_negate_equiv_negated_q
#print axioms buildHopChain_valid_order
#print axioms attachHopsIdempotent_noop_when_all_present
#print axioms attachHopsIdempotent_preserves_distinct_keys
#print axioms attachHopsIdempotent_preserves_valid_order
#print axioms multiHop_nullable_ancestor_propagates_left_outer
#print axioms fk_related_field_disambiguation_blocks_shadowed_lookup
#print axioms stdLookup_bits_pairwise_disjoint
#print axioms stdLookup_mask_membership_exact
#print axioms custom_class_lookup_registration_forces_fallback_and_stale
#print axioms instance_lookup_forces_fallback
#print axioms validated_fast_lookup_matches_live
#print axioms empty_in_short_circuit_always_false
#print axioms negated_empty_in_always_true
#print axioms range_equiv_gte_and_lte_3vl
#print axioms negated_range_null_guarded_retains_null

end Stochelo
