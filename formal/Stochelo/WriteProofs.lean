import Stochelo.Semantics
import Stochelo.Compiler
import Stochelo.Proofs
import Stochelo.Writes

namespace Stochelo

def TableWellTyped (schema : TableSchema) (rows : List Row) : Prop :=
  ∀ r ∈ rows, RowWellTyped schema r

private theorem list_map_eq_of_mem {α β : Type} (f g : α → β) (xs : List α)
    (h : ∀ x ∈ xs, f x = g x) :
    xs.map f = xs.map g := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.map_cons]
    rw [h x (List.mem_cons_self ..)]
    congr 1
    exact ih (fun y hy => h y (List.mem_cons_of_mem x hy))

private theorem list_filter_eq_of_mem {α : Type} (p q : α → Bool) (xs : List α)
    (h : ∀ x ∈ xs, p x = q x) :
    xs.filter p = xs.filter q := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.filter_cons]
    rw [h x (List.mem_cons_self ..)]
    cases q x with
    | true =>
      simp only [↓reduceIte]
      congr 1
      exact ih (fun y hy => h y (List.mem_cons_of_mem x hy))
    | false =>
      simp only [Bool.false_eq_true, ↓reduceIte]
      exact ih (fun y hy => h y (List.mem_cons_of_mem x hy))

-- Theorem W1: Compiled SQL UPDATE is semantically identical to Django UPDATE (rows + affected count)

theorem compileUpdate_sound (schema : TableSchema) (pred : FilterNode)
    (assignments : List (String × Val)) (rows : List Row)
    (hwt : TableWellTyped schema rows) (hwf : FilterWellFormed pred) :
    evalSqlUpdate (compileFilter schema false pred) assignments rows =
      applyUpdateDjango pred assignments rows := by
  unfold evalSqlUpdate applyUpdateDjango
  have hMap :
      rows.map (fun r => if (evalSqlExpr (compileFilter schema false pred) r).isTrue
                         then applyAssignments assignments r else r) =
      rows.map (fun r => if evalFilterDjango pred r
                         then applyAssignments assignments r else r) := by
    apply list_map_eq_of_mem
    intro r hr
    rw [compileFilter_sound schema pred r (hwt r hr) hwf]
  have hFilt :
      rows.filter (fun r => (evalSqlExpr (compileFilter schema false pred) r).isTrue) =
      rows.filter (fun r => evalFilterDjango pred r) := by
    apply list_filter_eq_of_mem
    intro r hr
    rw [compileFilter_sound schema pred r (hwt r hr) hwf]
  rw [hMap, hFilt]

-- Theorem W2: Compiled SQL DELETE is semantically identical to Django DELETE (surviving rows + deleted count)

theorem compileDelete_sound (schema : TableSchema) (pred : FilterNode) (rows : List Row)
    (hwt : TableWellTyped schema rows) (hwf : FilterWellFormed pred) :
    evalSqlDelete (compileFilter schema false pred) rows =
      applyDeleteDjango pred rows := by
  unfold evalSqlDelete applyDeleteDjango
  have hSurv :
      rows.filter (fun r => !(evalSqlExpr (compileFilter schema false pred) r).isTrue) =
      rows.filter (fun r => !(evalFilterDjango pred r)) := by
    apply list_filter_eq_of_mem
    intro r hr
    rw [compileFilter_sound schema pred r (hwt r hr) hwf]
  have hDel :
      rows.filter (fun r => (evalSqlExpr (compileFilter schema false pred) r).isTrue) =
      rows.filter (fun r => evalFilterDjango pred r) := by
    apply list_filter_eq_of_mem
    intro r hr
    rw [compileFilter_sound schema pred r (hwt r hr) hwf]
  rw [hSurv, hDel]

-- Theorem W3: Row conservation laws for UPDATE and DELETE

private theorem filter_partition_length {α : Type} (p : α → Bool) (xs : List α) :
    (xs.filter (fun x => !(p x))).length + (xs.filter p).length = xs.length := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.filter_cons, List.length_cons]
    cases p x with
    | true =>
      simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte, List.length_cons]
      omega
    | false =>
      simp only [Bool.not_false, ↓reduceIte, Bool.false_eq_true, List.length_cons]
      omega

theorem delete_conservation (pred : FilterNode) (rows : List Row) :
    let res := applyDeleteDjango pred rows
    res.1.length + res.2 = rows.length := by
  unfold applyDeleteDjango
  exact filter_partition_length (fun r => evalFilterDjango pred r) rows

theorem update_preserves_length (pred : FilterNode) (assignments : List (String × Val))
    (rows : List Row) :
    (applyUpdateDjango pred assignments rows).1.length = rows.length := by
  simp [applyUpdateDjango]

-- Theorem W4: Bulk-insert batch chunking preserves exact row sequence

theorem chunkList_flatten {α : Type} (batchSize : Nat) (hPos : 0 < batchSize) (xs : List α) :
    (chunkList batchSize hPos xs).flatten = xs := by
  induction xs using chunkList.induct batchSize hPos with
  | case1 =>
    simp [chunkList]
  | case2 x tl _ ih =>
    rw [chunkList]
    simp only [List.flatten_cons]
    rw [ih]
    exact List.take_append_drop batchSize (x :: tl)

-- Theorem W5: Write SQL placeholder-to-parameter bijection (INSERT, BULK INSERT, UPDATE, DELETE)

private theorem countParamTokens_joinParamRow (vals : List Val) :
    countParamTokens (joinParamRow vals) = vals.length := by
  induction vals with
  | nil => rfl
  | cons v rest ih =>
    cases rest with
    | nil => rfl
    | cons v2 rest2 =>
      simp only [joinParamRow, countParamTokens, List.length_cons] at ih ⊢
      omega

theorem renderInsertTokens_placeholder_bijection (table : String) (cols : List String)
    (rows : List (List Val)) (returningCol : Option String) :
    countParamTokens (renderInsertTokens table cols rows returningCol) =
      (materializeSql (renderInsertTokens table cols rows returningCol)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length _

theorem renderUpdateTokens_placeholder_bijection (schema : TableSchema) (dialect : Dialect)
    (assignments : List (String × Val)) (filter : FilterNode) :
    countParamTokens (renderUpdateTokens schema dialect assignments filter) =
      (materializeSql (renderUpdateTokens schema dialect assignments filter)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length _

theorem renderDeleteTokens_placeholder_bijection (schema : TableSchema) (dialect : Dialect)
    (filter : FilterNode) :
    countParamTokens (renderDeleteTokens schema dialect filter) =
      (materializeSql (renderDeleteTokens schema dialect filter)).2.length := by
  unfold materializeSql
  exact countParamTokens_eq_extractParams_length _

private theorem countParamTokens_renderValueRows_uniform (colsLen : Nat) (rows : List (List Val))
    (hUnif : ∀ r ∈ rows, r.length = colsLen) :
    countParamTokens (renderValueRows rows) = rows.length * colsLen := by
  induction rows with
  | nil => simp [renderValueRows, countParamTokens]
  | cons r rest ih =>
    have hr : r.length = colsLen := hUnif r (List.mem_cons_self ..)
    have hrest : ∀ x ∈ rest, x.length = colsLen :=
      fun x hx => hUnif x (List.mem_cons_of_mem r hx)
    cases rest with
    | nil =>
      simp only [renderValueRows, List.append_assoc, List.length_cons, List.length_nil]
      have h1 : countParamTokens ([SqlToken.raw "("] ++ (joinParamRow r ++ [SqlToken.raw ")"])) =
          countParamTokens (joinParamRow r) := by
        induction joinParamRow r with
        | nil => rfl
        | cons hd tl iht =>
          cases hd <;> simp [countParamTokens] at iht ⊢ <;> omega
      rw [h1, countParamTokens_joinParamRow, hr]
      omega
    | cons r2 rest2 =>
      simp only [renderValueRows]
      have hApp : ∀ (a b : List SqlToken),
          countParamTokens (a ++ b) = countParamTokens a + countParamTokens b := by
        intro a b
        induction a with
        | nil => simp [countParamTokens]
        | cons hd tl iha =>
          cases hd <;> simp [countParamTokens, iha, Nat.add_assoc]
      rw [hApp, hApp, hApp]
      simp only [countParamTokens, Nat.zero_add, Nat.add_zero]
      rw [countParamTokens_joinParamRow, hr, ih hrest]
      simp only [List.length_cons, Nat.succ_mul]
      omega

theorem renderInsertTokens_param_count_exact (table : String) (cols : List String)
    (rows : List (List Val)) (returningCol : Option String)
    (hNonEmpty : cols ≠ []) (hUnif : ∀ r ∈ rows, r.length = cols.length) :
    (materializeSql (renderInsertTokens table cols rows returningCol)).2.length =
      rows.length * cols.length := by
  rw [← renderInsertTokens_placeholder_bijection]
  unfold renderInsertTokens
  have hNotEmpty : cols.isEmpty = false := by
    cases cols with
    | nil => contradiction
    | cons _ _ => rfl
  simp only [hNotEmpty, Bool.false_eq_true, ↓reduceIte]
  have hApp : ∀ (a b : List SqlToken),
      countParamTokens (a ++ b) = countParamTokens a + countParamTokens b := by
    intro a b
    induction a with
    | nil => simp [countParamTokens]
    | cons hd tl iha =>
      cases hd <;> simp [countParamTokens, iha, Nat.add_assoc]
  rw [hApp, hApp, countParamTokens_renderValueRows_uniform cols.length rows hUnif]
  cases returningCol <;> simp [countParamTokens]

private theorem countParamTokens_renderUnnestArgs (typedCols : List (String × Val)) :
    countParamTokens (renderUnnestArgs typedCols) = typedCols.length := by
  induction typedCols with
  | nil => rfl
  | cons hd rest ih =>
    cases hd with
    | mk pgType colArr =>
      cases rest with
      | nil => rfl
      | cons hd2 rest2 =>
        simp only [renderUnnestArgs, List.cons_append, List.nil_append, countParamTokens,
          List.length_cons] at ih ⊢
        omega

theorem renderPgUnnestInsertTokens_param_count_exact (table : String) (cols : List String)
    (typedCols : List (String × Val)) (returningCol : Option String) :
    (materializeSql (renderPgUnnestInsertTokens table cols typedCols returningCol)).2.length =
      typedCols.length := by
  unfold materializeSql
  rw [← countParamTokens_eq_extractParams_length]
  unfold renderPgUnnestInsertTokens
  have hApp : ∀ (a b : List SqlToken),
      countParamTokens (a ++ b) = countParamTokens a + countParamTokens b := by
    intro a b
    induction a with
    | nil => simp [countParamTokens]
    | cons hd tl iha =>
      cases hd <;> simp [countParamTokens, iha, Nat.add_assoc]
  rw [hApp, hApp, hApp, countParamTokens_renderUnnestArgs]
  cases returningCol <;> simp [countParamTokens]

-- Theorem W6: Write strangler router soundness & completeness

theorem routeCreate_sound (req : CreateRequest) :
    routeCreate req = .native ↔ SupportedCreate req := by
  cases req with
  | mk v1 v2 v3 v4 v5 v6 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;> cases v6 <;>
      simp [routeCreate, SupportedCreate]

theorem routeBulkCreate_sound (req : BulkCreateRequest) :
    routeBulkCreate req = .native ↔ SupportedBulkCreate req := by
  cases req with
  | mk v1 v2 v3 v4 v5 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;>
      simp [routeBulkCreate, SupportedBulkCreate]

theorem routeUpdate_sound (req : UpdateRequest) :
    routeUpdate req = .native ↔ SupportedUpdate req := by
  cases req with
  | mk v1 v2 v3 v4 v5 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;>
      simp [routeUpdate, SupportedUpdate]

theorem routeDelete_sound (req : DeleteRequest) :
    routeDelete req = .native ↔ SupportedDelete req := by
  cases req with
  | mk v1 v2 v3 v4 v5 v6 v7 =>
    cases v1 <;> cases v2 <;> cases v3 <;> cases v4 <;> cases v5 <;> cases v6 <;> cases v7 <;>
      simp [routeDelete, SupportedDelete]

end Stochelo
