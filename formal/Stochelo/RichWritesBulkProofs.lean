import Stochelo.RichWritesBulk

namespace Stochelo

/-- Theorem 1: Python tuples and Python lists with identical elements serialize to the exact
same JSON array AST under any encoder. -/
theorem json_tuple_equals_list_serialization
    (customEnc : String → Option JsonNode) (xs : List PyJsonVal) :
    serializeJson customEnc (.tuple xs) = serializeJson customEnc (.list xs) := by
  rfl

/-- Theorem 2: Standard JSON admissibility treats Python tuples identically to Python lists. -/
theorem json_tuple_admissible_iff_list (xs : List PyJsonVal) :
    isValidStandardJson (.tuple xs) = isValidStandardJson (.list xs) := by
  rfl

mutual
/-- Theorem 3: Every value admitted by `isValidStandardJson` serializes successfully and its
serialized JSON AST is completely independent of any custom encoder hook. -/
theorem valid_standard_json_serializes_independently
    (enc1 enc2 : String → Option JsonNode) :
    ∀ v : PyJsonVal,
      isValidStandardJson v = true →
      ∃ j, serializeJson enc1 v = some j ∧ serializeJson enc2 v = some j
  | .null, _ => ⟨.jNull, rfl, rfl⟩
  | .bool b, _ => ⟨.jBool b, rfl, rfl⟩
  | .int n, _ => ⟨.jInt n, rfl, rfl⟩
  | .finiteFloat bits, _ => ⟨.jFloat bits, rfl, rfl⟩
  | .nonFiniteFloat, h => by simp [isValidStandardJson] at h
  | .str s, _ => ⟨.jStr s, rfl, rfl⟩
  | .list xs, h => by
    have ⟨js, h1, h2⟩ := valid_standard_json_list_serializes enc1 enc2 xs h
    exact ⟨.jArray js, by simp [serializeJson, h1], by simp [serializeJson, h2]⟩
  | .tuple xs, h => by
    have ⟨js, h1, h2⟩ := valid_standard_json_list_serializes enc1 enc2 xs h
    exact ⟨.jArray js, by simp [serializeJson, h1], by simp [serializeJson, h2]⟩
  | .dict kvs, h => by
    have ⟨jkvs, h1, h2⟩ := valid_standard_json_dict_serializes enc1 enc2 kvs h
    exact ⟨.jObject jkvs, by simp [serializeJson, h1], by simp [serializeJson, h2]⟩
  | .customObj _, h => by simp [isValidStandardJson] at h
  | .exprNode, h => by simp [isValidStandardJson] at h

theorem valid_standard_json_list_serializes
    (enc1 enc2 : String → Option JsonNode) :
    ∀ xs : List PyJsonVal,
      isValidStandardJsonList xs = true →
      ∃ js, serializeJsonList enc1 xs = some js ∧ serializeJsonList enc2 xs = some js
  | [], _ => ⟨[], rfl, rfl⟩
  | x :: xs, h => by
    simp only [isValidStandardJsonList, Bool.and_eq_true] at h
    have ⟨jx, hx1, hx2⟩ := valid_standard_json_serializes_independently enc1 enc2 x h.1
    have ⟨jxs, hxs1, hxs2⟩ := valid_standard_json_list_serializes enc1 enc2 xs h.2
    exact ⟨jx :: jxs,
      by simp [serializeJsonList, hx1, hxs1],
      by simp [serializeJsonList, hx2, hxs2]⟩

theorem valid_standard_json_dict_serializes
    (enc1 enc2 : String → Option JsonNode) :
    ∀ kvs : List (String × PyJsonVal),
      isValidStandardJsonDict kvs = true →
      ∃ jkvs, serializeJsonDict enc1 kvs = some jkvs ∧ serializeJsonDict enc2 kvs = some jkvs
  | [], _ => ⟨[], rfl, rfl⟩
  | (k, v) :: kvs, h => by
    simp only [isValidStandardJsonDict, Bool.and_eq_true] at h
    have ⟨jv, hv1, hv2⟩ := valid_standard_json_serializes_independently enc1 enc2 v h.1
    have ⟨jkvs, hk1, hk2⟩ := valid_standard_json_dict_serializes enc1 enc2 kvs h.2
    exact ⟨(k, jv) :: jkvs,
      by simp [serializeJsonDict, hv1, hk1],
      by simp [serializeJsonDict, hv2, hk2]⟩
end

/-- Theorem 4: ORM expression nodes are never admitted as JSON write/lookup literals even
when a custom `JSONEncoder` is configured, while custom-encoded objects are admitted iff
a custom encoder is configured. -/
theorem json_admissibility_expr_and_custom_encoder
    (hasCustom : Bool) (tag : String) :
    isAdmissibleJsonWrite hasCustom .exprNode = false ∧
    isAdmissibleJsonWrite hasCustom (.customObj tag) = hasCustom := by
  simp [isAdmissibleJsonWrite, isValidStandardJson]

/-- Theorem 5: Writing Python `None` to a `JSONField` binds SQL `NULL`, while an exact lookup
for `None` binds the JSON `'null'` literal (matching Django `JSONField.get_db_prep_save` vs
`JSONExact`). -/
theorem json_none_write_vs_exact_lookup (customEnc : String → Option JsonNode) :
    bindJsonWrite customEnc .null = some .sqlNull ∧
    bindJsonExactLookup customEnc .null = some (.jsonValue .jNull) ∧
    bindJsonWrite customEnc .null ≠ bindJsonExactLookup customEnc .null := by
  simp [bindJsonWrite, bindJsonExactLookup, serializeJson]

/-- Theorem 6: An unsaved related object (`rel.pk = none`) in `fields_cache` is always
rejected by `syncBulkFkField` regardless of database alias or router policy. -/
theorem bulk_fk_unsaved_rejected
    (targetDb : String) (allowRel : String → String → Bool)
    (attVal : Option Int) (relDb : String) :
    syncBulkFkField targetDb allowRel
      { attVal := attVal, cached := some (some { pk := none, db := relDb }) } =
      .errUnsaved := by
  rfl

/-- Theorem 7: A saved related object from a different database rejected by the router
produces `.errCrossDb` before any bulk insert or update executes. -/
theorem bulk_fk_cross_db_rejected
    (targetDb relDb : String) (allowRel : String → String → Bool)
    (attVal : Option Int) (rpk : Int)
    (hDiff : relDb ≠ targetDb)
    (hDisallow : allowRel relDb targetDb = false) :
    syncBulkFkField targetDb allowRel
      { attVal := attVal, cached := some (some { pk := some rpk, db := relDb }) } =
      .errCrossDb := by
  have hNe : (relDb != targetDb) = true := bne_iff_ne.mpr hDiff
  simp [syncBulkFkField, hNe, hDisallow]

/-- Theorem 8: When a saved related object is cached on a same-database (or router-allowed)
object and `attname` is unset (`none`), `syncBulkFkField` synchronizes `attname` to
`some rpk` before insert/update. -/
theorem bulk_fk_saved_empty_att_syncs_pk
    (targetDb : String) (allowRel : String → String → Bool)
    (rel : RelObjState) (rpk : Int)
    (hPk : rel.pk = some rpk)
    (hDbOk : rel.db = targetDb ∨ allowRel rel.db targetDb = true) :
    syncBulkFkField targetDb allowRel { attVal := none, cached := some (some rel) } =
      .ok (some rpk) false := by
  simp only [syncBulkFkField, hPk]
  rcases hDbOk with hEq | hAllow
  · simp [hEq]
  · simp [hAllow]

/-- Theorem 9: When `attname` was manually updated to a different value `cur ≠ rpk`,
`syncBulkFkField` preserves the explicit `cur` and clears the stale `fields_cache` entry,
matching Django's `Model._prepare_related_fields_for_save`. -/
theorem bulk_fk_mismatched_att_clears_stale_cache
    (targetDb : String) (allowRel : String → String → Bool)
    (rel : RelObjState) (rpk cur : Int)
    (hPk : rel.pk = some rpk)
    (hDbOk : rel.db = targetDb ∨ allowRel rel.db targetDb = true)
    (hNe : cur ≠ rpk) :
    syncBulkFkField targetDb allowRel { attVal := some cur, cached := some (some rel) } =
      .ok (some cur) true := by
  have hBeqFalse : (cur == rpk) = false := beq_false_of_ne hNe
  simp only [syncBulkFkField, hPk]
  rcases hDbOk with hEq | hAllow
  · simp [hEq, hBeqFalse]
  · simp [hAllow, hBeqFalse]

/-- Theorem 10: Every successful `syncBulkFkField` call establishes `bulkFkPostInvariant`:
any retained cached related object is guaranteed to have a saved PK matching `syncedAtt`. -/
theorem bulk_fk_sync_establishes_post_invariant
    (targetDb : String) (allowRel : String → String → Bool)
    (f : BulkFkField) (syncedAtt : Option Int) (cleared : Bool)
    (hOk : syncBulkFkField targetDb allowRel f = .ok syncedAtt cleared) :
    bulkFkPostInvariant f syncedAtt cleared := by
  unfold bulkFkPostInvariant
  unfold syncBulkFkField at hOk
  cases hC : f.cached with
  | none =>
    simp [hC] at hOk
    exact hOk.1.symm
  | some mrel =>
    cases mrel with
    | none =>
      simp [hC] at hOk
      exact hOk.1.symm
    | some rel =>
      simp only [hC] at hOk
      cases hPk : rel.pk with
      | none => simp [hPk] at hOk
      | some rpk =>
        simp only [hPk] at hOk
        split at hOk
        · cases hOk
        · cases hAtt : f.attVal with
          | none =>
            simp [hAtt] at hOk
            intro _
            exact ⟨rpk, hPk, hOk.1.symm⟩
          | some cur =>
            simp only [hAtt] at hOk
            split at hOk
            · rename_i hEq
              simp only [BulkFkResult.ok.injEq] at hOk
              intro _
              have hCurEq : cur = rpk := beq_iff_eq.mp hEq
              exact ⟨rpk, hPk, by rw [← hOk.1, hCurEq]⟩
            · simp only [BulkFkResult.ok.injEq] at hOk
              intro hClrFalse
              rw [← hOk.2] at hClrFalse
              cases hClrFalse

/-- Theorem 11: A `bulk_create` / `bulk_update` batch containing any unsaved cached related
object always fails batch synchronization (`syncBulkBatch = none`). -/
theorem bulk_batch_rejects_any_unsaved
    (targetDb : String) (allowRel : String → String → Bool)
    (pre post : List BulkFkField) (attVal : Option Int) (relDb : String) :
    syncBulkBatch targetDb allowRel
      (pre ++ { attVal := attVal, cached := some (some { pk := none, db := relDb }) } :: post) =
      none := by
  induction pre with
  | nil =>
    simp [syncBulkBatch, syncBulkFkField]
  | cons f fs ih =>
    simp only [List.cons_append, syncBulkBatch]
    rw [ih]
    cases syncBulkFkField targetDb allowRel f <;> rfl

/-- Theorem 12: `BinaryField` write/read round-trip soundness: encoding any Python binary
input (`bytes`, `bytearray`, `memoryview`, or `None`) to `DbBlobVal` and decoding back
recovers the exact underlying byte sequence (or `none` for SQL `NULL`). -/
theorem binary_field_roundtrip_sound (x : PyBinaryInput) :
    decodeBinaryDb (encodeBinaryDb x) = binaryBytes x := by
  cases x <;> rfl

/-- Theorem 13: Representation invariance across `bytes`, `bytearray`, and `memoryview`:
all three produce the identical database BLOB encoding and identical exact-lookup results. -/
theorem binary_field_representation_invariance (bs : List UInt8) (stored : DbBlobVal) :
    encodeBinaryDb (.bytesVal bs) = encodeBinaryDb (.bytearrayVal bs) ∧
    encodeBinaryDb (.bytesVal bs) = encodeBinaryDb (.memoryviewVal bs) ∧
    binaryExactMatch stored (.bytesVal bs) = binaryExactMatch stored (.bytearrayVal bs) ∧
    binaryExactMatch stored (.bytesVal bs) = binaryExactMatch stored (.memoryviewVal bs) := by
  simp [encodeBinaryDb, binaryExactMatch]

/-- Theorem 14: `BinaryField` exact match between an encoded non-null value and another
input equals `TriBool.ofBool (bs1 == bs2)`, and `NULL` never falsely matches non-null bytes. -/
theorem binary_field_exact_lookup_sound (bs1 bs2 : List UInt8) (q : PyBinaryInput) :
    binaryExactMatch (encodeBinaryDb (.bytesVal bs1)) (.memoryviewVal bs2) =
      TriBool.ofBool (bs1 == bs2) ∧
    binaryExactMatch .null q = .u ∧
    (encodeBinaryDb q = .null ↔ q = .null) := by
  refine ⟨rfl, rfl, ?_⟩
  cases q <;> simp [encodeBinaryDb]

/-- Theorem 15: Bounded base-10 integer string coercion only returns values strictly within
`[lo, hi]` and forces fallback (`none`) for invalid parses or out-of-range integers. -/
theorem int_string_coercion_sound (lo hi : Int) (parsed : Option Int) :
    (∀ n, coerceIntStringInBounds lo hi parsed = some n → lo ≤ n ∧ n ≤ hi) ∧
    coerceIntStringInBounds lo hi none = none ∧
    (∀ n, (n < lo ∨ hi < n) → coerceIntStringInBounds lo hi (some n) = none) := by
  refine ⟨?_, rfl, ?_⟩
  · intro n h
    unfold coerceIntStringInBounds at h
    cases parsed with
    | none => cases h
    | some m =>
      simp only at h
      split at h
      · rename_i hCond
        simp only [Option.some.injEq] at h
        subst h
        simp only [Bool.and_eq_true, decide_eq_true_eq] at hCond
        exact hCond
      · cases h
  · intro n hOut
    unfold coerceIntStringInBounds
    have hFalse : (decide (lo ≤ n) && decide (n ≤ hi)) = false := by
      rcases hOut with hLt | hGt
      · have : ¬(lo ≤ n) := Int.not_le.mpr hLt
        simp [this]
      · have : ¬(n ≤ hi) := Int.not_le.mpr hGt
        simp [this]
    simp [hFalse]

end Stochelo
