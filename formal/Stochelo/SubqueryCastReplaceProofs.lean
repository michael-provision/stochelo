import Stochelo.SubqueryCastReplace

namespace Stochelo.SubqueryCastReplace

/-- Theorem 1: `Cast` strictly propagates `NULL` for every supported target type. -/
theorem evalCast_null (t : CastTarget) : evalCast t .null = .null := by
  rfl

/-- Theorem 2: `Cast` to any non-fallible target (`int`, `text`, `uuid`, `bool`, `decimal`)
always yields a non-null result on any non-null input. -/
theorem evalCast_nonnull_of_safe_target
    (t : CastTarget) (v : Val)
    (hSafe : castTargetCanFailToNull t = false)
    (hVal : v ≠ .null) :
    evalCast t v ≠ .null := by
  cases v with
  | null => exact absurd rfl hVal
  | int n =>
    cases t <;> simp [castTargetCanFailToNull] at hSafe <;> simp [evalCast]
  | str s =>
    cases t <;> simp [castTargetCanFailToNull] at hSafe <;> simp [evalCast]
    all_goals
      cases s.toInt? <;> simp
  | bool b =>
    cases t <;> simp [castTargetCanFailToNull] at hSafe <;> simp [evalCast]

/-- Theorem 3: `castCanBeNull` is sound: whenever it returns `false` and the input is non-null,
the cast result is guaranteed non-null (so 3VL negation guards can be elided safely). -/
theorem castCanBeNull_sound
    (t : CastTarget) (v : Val) (innerNull : Bool)
    (hFlag : castCanBeNull t innerNull = false)
    (hVal : v ≠ .null) :
    evalCast t v ≠ .null := by
  unfold castCanBeNull at hFlag
  have hSafe : castTargetCanFailToNull t = false := by
    cases h : castTargetCanFailToNull t
    · rfl
    · simp [h] at hFlag
  exact evalCast_nonnull_of_safe_target t v hSafe hVal

/-- Theorem 4: `Replace` strictly propagates `NULL` from any of its three arguments. -/
theorem evalReplace_null_propagation (a b c : Val) :
    (a = .null → evalReplace a b c = .null) ∧
    (b = .null → evalReplace a b c = .null) ∧
    (c = .null → evalReplace a b c = .null) := by
  refine ⟨?_, ?_, ?_⟩
  · intro ha; subst ha; rfl
  · intro hb; subst hb; cases a <;> rfl
  · intro hc; subst hc; cases a <;> cases b <;> rfl

/-- Theorem 5: `Replace(Cast(v, TextField), pat, rep)` is guaranteed non-null whenever `v` is
non-null and `pat`, `rep` are non-null strings (covering `Replace(Cast(OuterRef("pk"), TextField()), ...)`). -/
theorem replace_cast_text_nonnull
    (v : Val) (pat rep : String) (hv : v ≠ .null) :
    evalReplace (evalCast .text v) (.str pat) (.str rep) ≠ .null := by
  cases v with
  | null => exact absurd rfl hv
  | int n => simp [evalCast, evalReplace]
  | str s => simp [evalCast, evalReplace]
  | bool b => simp [evalCast, evalReplace]

-- Mutual structural invariants for the counter-threaded subquery alias allocator.
mutual
  theorem allocSubqTree_invariants (t : SubqTree) (n : Nat) :
      n < (allocSubqTree n t).1 ∧
      (∀ id ∈ (allocSubqTree n t).2, n ≤ id ∧ id < (allocSubqTree n t).1) ∧
      (allocSubqTree n t).2.Nodup := by
    cases t with
    | node children =>
      have hStep := allocSubqForest_invariants children (n + 1)
      rcases hStep with ⟨hLe, hBounds, hNodup⟩
      refine ⟨?_, ?_, ?_⟩
      · simp only [allocSubqTree]
        omega
      · intro id hMem
        simp only [allocSubqTree, List.mem_cons] at hMem ⊢
        rcases hMem with rfl | hChild
        · omega
        · have hb := hBounds id hChild
          omega
      · simp only [allocSubqTree, List.nodup_cons]
        refine ⟨?_, hNodup⟩
        intro hIn
        have hb := hBounds n hIn
        omega

  theorem allocSubqForest_invariants (ts : List SubqTree) (n : Nat) :
      n ≤ (allocSubqForest n ts).1 ∧
      (∀ id ∈ (allocSubqForest n ts).2, n ≤ id ∧ id < (allocSubqForest n ts).1) ∧
      (allocSubqForest n ts).2.Nodup := by
    cases ts with
    | nil =>
      simp [allocSubqForest]
    | cons c rest =>
      have hC := allocSubqTree_invariants c n
      have hR := allocSubqForest_invariants rest (allocSubqTree n c).1
      rcases hC with ⟨hCLt, hCBounds, hCNodup⟩
      rcases hR with ⟨hRLe, hRBounds, hRNodup⟩
      refine ⟨?_, ?_, ?_⟩
      · simp only [allocSubqForest]
        omega
      · intro id hMem
        simp only [allocSubqForest, List.mem_append] at hMem ⊢
        rcases hMem with h1 | h2
        · have hb := hCBounds id h1
          omega
        · have hb := hRBounds id h2
          omega
      · simp only [allocSubqForest, List.nodup_append]
        refine ⟨hCNodup, hRNodup, ?_⟩
        intro x hx y hy hEq
        have hbx := hCBounds x hx
        have hby := hRBounds y hy
        omega
end

/-- Theorem 6: Every subquery in an arbitrarily nested and branched subquery tree receives a
globally unique numeric ID (no collisions at any depth). -/
theorem nested_subquery_ids_fresh (t : SubqTree) (startId : Nat) :
    (allocSubqTree startId t).2.Nodup :=
  (allocSubqTree_invariants t startId).2.2

/-- Mapping an injective function preserves `List.Nodup`. -/
theorem nodup_map_of_inj {α β : Type} {f : α → β}
    (hInj : ∀ a b, f a = f b → a = b) :
    ∀ {xs : List α}, xs.Nodup → (xs.map f).Nodup
  | [], _ => List.nodup_nil
  | x :: xs, h => by
    rw [List.nodup_cons] at h
    simp only [List.map_cons, List.nodup_cons, List.mem_map]
    refine ⟨?_, nodup_map_of_inj hInj h.2⟩
    rintro ⟨y, hy, hEq⟩
    have hxy : y = x := hInj y x hEq
    subst hxy
    exact h.1 hy

/-- Theorem 7: All subquery base aliases allocated across any arbitrarily nested subquery tree
are pairwise distinct and never collide with outer joins or inner subquery join aliases. -/
theorem nested_subquery_aliases_disjoint (t : SubqTree) (startId : Nat) :
    ((allocSubqTree startId t).2.map SqlTableAlias.subqBase).Nodup ∧
    (∀ k j, SqlTableAlias.subqBase k ≠ SqlTableAlias.outerJoin j) ∧
    (∀ k1 k2 j, SqlTableAlias.subqBase k1 ≠ SqlTableAlias.subqJoin k2 j) ∧
    (∀ k1 k2 j1 j2, k1 ≠ k2 → SqlTableAlias.subqJoin k1 j1 ≠ SqlTableAlias.subqJoin k2 j2) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · exact nodup_map_of_inj (fun _ _ h => SqlTableAlias.subqBase.inj h)
      (nested_subquery_ids_fresh t startId)
  · intro k j h; cases h
  · intro k1 k2 j h; cases h
  · intro k1 k2 j1 j2 hNe hEq
    cases hEq
    exact hNe rfl

/-- Theorem 8: Multi-level `OuterScope` stack resolution is shift-invariant: pushing an inner
subquery scope onto the outer scope stack leaves every `OuterRef` at depth `d + 1` bound to the
exact same ancestor scope as depth `d` in the enclosing query (zero shadowing). -/
theorem outerScope_push_preserves_depth (inner : SqlTableAlias) (stack : List SqlTableAlias)
    (d : Nat) (hd : d ≥ 1) :
    resolveOuterScope (inner :: stack) (d + 1) = resolveOuterScope stack d := by
  cases d with
  | zero => omega
  | succ k =>
    simp [resolveOuterScope]

/-- Auxiliary lemma characterizing `Val.sqlEq` returning `.t`, `.f`, or `.u`. -/
private theorem sqlEq_eq_t_iff (a b : Val) :
    Val.sqlEq a b = .t ↔ a ≠ .null ∧ a = b := by
  cases a with
  | null => simp [Val.sqlEq]
  | int x =>
    cases b with
    | null => simp [Val.sqlEq]
    | int y =>
      by_cases h : x = y
      · subst h; simp [Val.sqlEq, TriBool.ofBool]
      · simp [Val.sqlEq, TriBool.ofBool, h]
    | str _ => simp [Val.sqlEq, TriBool.ofBool]
    | bool _ => simp [Val.sqlEq, TriBool.ofBool]
  | str x =>
    cases b with
    | null => simp [Val.sqlEq]
    | str y =>
      by_cases h : x = y
      · subst h; simp [Val.sqlEq, TriBool.ofBool]
      · simp [Val.sqlEq, TriBool.ofBool, h]
    | int _ => simp [Val.sqlEq, TriBool.ofBool]
    | bool _ => simp [Val.sqlEq, TriBool.ofBool]
  | bool x =>
    cases b with
    | null => simp [Val.sqlEq]
    | bool y =>
      by_cases h : x = y
      · subst h; simp [Val.sqlEq, TriBool.ofBool]
      · simp [Val.sqlEq, TriBool.ofBool, h]
    | int _ => simp [Val.sqlEq, TriBool.ofBool]
    | str _ => simp [Val.sqlEq, TriBool.ofBool]

private theorem triBool_or_isTrue (x y : TriBool) :
    (TriBool.or x y).isTrue = (x.isTrue || y.isTrue) := by
  cases x <;> cases y <;> rfl

/-- Theorem 9: SQL 3VL `IN (SELECT ...)` evaluates to true iff the LHS is non-null and equal
to at least one value returned by the inner subquery. -/
theorem evalInSubquerySql_isTrue_iff (lhs : Val) (vals : List Val) :
    (evalInSubquerySql lhs vals).isTrue = true ↔ lhs ≠ .null ∧ lhs ∈ vals := by
  induction vals with
  | nil =>
    simp [evalInSubquerySql, TriBool.isTrue]
  | cons v rest ih =>
    unfold evalInSubquerySql
    rw [triBool_or_isTrue, Bool.or_eq_true]
    have hHead : (Val.sqlEq lhs v).isTrue = true ↔ lhs ≠ .null ∧ lhs = v := by
      cases hEq : Val.sqlEq lhs v with
      | t =>
        rcases (sqlEq_eq_t_iff lhs v).mp hEq with ⟨h1, h2⟩
        subst h2
        simp [TriBool.isTrue, h1]
      | f =>
        simp only [TriBool.isTrue, Bool.false_eq_true, false_iff]
        intro hBoth
        have hT := (sqlEq_eq_t_iff lhs v).mpr hBoth
        rw [hEq] at hT
        cases hT
      | u =>
        simp only [TriBool.isTrue, Bool.false_eq_true, false_iff]
        intro hBoth
        have hT := (sqlEq_eq_t_iff lhs v).mpr hBoth
        rw [hEq] at hT
        cases hT
    rw [hHead, ih, List.mem_cons]
    constructor
    · rintro (⟨h1, h2⟩ | ⟨h1, h2⟩)
      · exact ⟨h1, Or.inl h2⟩
      · exact ⟨h1, Or.inr h2⟩
    · rintro ⟨h1, h2 | h2⟩
      · exact Or.inl ⟨h1, h2⟩
      · exact Or.inr ⟨h1, h2⟩

/-- Theorem 10: Reverse/M2M `IN (SELECT ...)` joined filter matches a parent row iff there exists
a related target row whose non-null PK is returned by the inner subquery. -/
theorem evalRelInSubquery_iff (targets : List Row) (pkCol : String) (subqVals : List Val) :
    evalRelInSubquery targets pkCol subqVals = true ↔
      ∃ t ∈ targets, t pkCol ≠ .null ∧ t pkCol ∈ subqVals := by
  unfold evalRelInSubquery
  rw [List.any_eq_true]
  constructor
  · rintro ⟨t, ht, hTrue⟩
    exact ⟨t, ht, (evalInSubquerySql_isTrue_iff (t pkCol) subqVals).mp hTrue⟩
  · rintro ⟨t, ht, hNonNull, hMem⟩
    exact ⟨t, ht, (evalInSubquerySql_isTrue_iff (t pkCol) subqVals).mpr ⟨hNonNull, hMem⟩⟩

/-- Theorem 11: An empty inner subquery always short-circuits reverse/M2M `IN (SELECT ...)` to
`false` regardless of joined target rows. -/
theorem evalRelInSubquery_empty (targets : List Row) (pkCol : String) :
    evalRelInSubquery targets pkCol [] = false := by
  unfold evalRelInSubquery
  simp [evalInSubquerySql, TriBool.isTrue]

/-- Theorem 12: Integer lookup coercion accepts valid numeric strings identically to raw
integers within bounds while rejecting invalid strings and booleans (forcing Django fallback). -/
theorem coerceIntLookup_sound (lo hi n : Int) (raw : String) (b : Bool) :
    coerceIntLookup lo hi (.validNumericStr n) = coerceIntLookup lo hi (.rawInt n) ∧
    coerceIntLookup lo hi (.invalidStr raw) = none ∧
    coerceIntLookup lo hi (.rawBool b) = none := by
  simp [coerceIntLookup]

end Stochelo.SubqueryCastReplace
