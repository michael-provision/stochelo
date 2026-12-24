import Stochelo.WireDecimalIpParity
import Stochelo.WireV2Proofs

namespace Stochelo

/-- Theorem 1: High-precision `DecimalField` (including `max_digits > 38` and
`decimal_places > 30`), `GenericIPAddressField`, and `DurationField` NEVER fall back out
of direct wire routing on either SQLite or PostgreSQL for any valid positive `max_digits`. -/
theorem selectDecimalIpWirePlan_no_fallback
    (d : WireDialect) (maxDigits dp : Nat) (hMdPos : maxDigits > 0) :
    (selectDecimalIpWirePlan d (.decimal maxDigits dp)).isSome = true ∧
    selectDecimalIpWirePlan d .genericIp = some (.direct .none) ∧
    selectDecimalIpWirePlan d .duration = some (.direct .duration) := by
  have hNe : (maxDigits == 0) = false := by
    cases maxDigits with
    | zero => omega
    | succ _ => rfl
  refine ⟨?_, rfl, rfl⟩
  cases d with
  | postgres =>
    simp [selectDecimalIpWirePlan, hMdPos]
  | sqlite =>
    simp only [selectDecimalIpWirePlan, hNe, Bool.false_eq_true, ↓reduceIte]
    split <;> rfl

/-- Theorem 2: On SQLite, evaluating the selected decimal wire plan for ANY valid
`DecimalField(max_digits, decimal_places)`, whether fast direct quantization
(`max_digits <= 38 ∧ decimal_places <= 30`) or high-precision hybrid wire
(`max_digits > 38 ∨ decimal_places > 30`), produces the exact same `QuantizedDecimal`
result as Django's `decimal.Context(prec=max_digits)` converter on every cell. -/
theorem sqlite_decimal_wire_plan_eq_django
    (maxDigits dp : Nat) (hMdPos : maxDigits > 0) (cell : SqliteDecimalCell) :
    ∃ plan,
      selectDecimalIpWirePlan .sqlite (.decimal maxDigits dp) = some plan ∧
      evalSqliteDecimalPlan plan maxDigits cell =
        some (djangoSqliteDecimalConvert maxDigits dp cell) := by
  have hNe : (maxDigits == 0) = false := by
    cases maxDigits with
    | zero => omega
    | succ _ => rfl
  by_cases hBound : dp ≤ maxWireSqliteDecimalPlaces ∧ maxDigits ≤ maxWireSqliteDecimalDigits
  · refine ⟨.direct (.decimalQuantized dp), ?_, ?_⟩
    · simp [selectDecimalIpWirePlan, hNe, hBound.1, hBound.2]
    · cases cell <;> rfl
  · refine ⟨.hybridSqliteDecimal maxDigits dp, ?_, rfl⟩
    have hCond :
        (decide (dp ≤ maxWireSqliteDecimalPlaces) && decide (maxDigits ≤ maxWireSqliteDecimalDigits)) =
          false := by
      cases h1 : decide (dp ≤ maxWireSqliteDecimalPlaces) <;>
        cases h2 : decide (maxDigits ≤ maxWireSqliteDecimalDigits)
      · rfl
      · rfl
      · rfl
      · exfalso
        exact hBound ⟨of_decide_eq_true h1, of_decide_eq_true h2⟩
    simp [selectDecimalIpWirePlan, hNe, hCond]

/-- Theorem 3: High-precision SQLite `DecimalField` (`max_digits > 38` or `decimal_places > 30`)
routes specifically to the hybrid wire plan preserving Django's `Context(prec=max_digits)`. -/
theorem sqlite_high_prec_decimal_routes_hybrid
    (maxDigits dp : Nat) (hMdPos : maxDigits > 0)
    (hHigh : maxDigits > maxWireSqliteDecimalDigits ∨ dp > maxWireSqliteDecimalPlaces) :
    selectDecimalIpWirePlan .sqlite (.decimal maxDigits dp) =
      some (.hybridSqliteDecimal maxDigits dp) := by
  have hNe : (maxDigits == 0) = false := by
    cases maxDigits with
    | zero => omega
    | succ _ => rfl
  rcases hHigh with hMd | hDp
  · have hF : decide (maxDigits ≤ maxWireSqliteDecimalDigits) = false := by
      exact decide_eq_false (Nat.not_le.mpr hMd)
    simp [selectDecimalIpWirePlan, hNe, hF]
  · have hF : decide (dp ≤ maxWireSqliteDecimalPlaces) = false := by
      exact decide_eq_false (Nat.not_le.mpr hDp)
    simp [selectDecimalIpWirePlan, hNe, hF]

/-- Theorem 4: SQLite `GenericIPAddressField` wire decoding is exact identity on every
string and preserves `NULL`. -/
theorem sqlite_ip_identity (cell : Option String) :
    decodeSqliteIpCell cell = cell := rfl

/-- Theorem 5: PostgreSQL `INET`/`CIDR` mask suffix formatting matches `inet_net_ntop`:
host `inet` addresses (`/32` IPv4, `/128` IPv6, `isCidr = false`) omit the suffix, whereas
any CIDR or partial netmask emits `/bits`. -/
theorem pg_inet_mask_suffix_exact
    (b0 b1 b2 b3 : UInt8) (words : List UInt16) (bits : Nat) :
    pgInetEmitsMaskSuffix (.ipv4 b0 b1 b2 b3 32 false) = false ∧
    pgInetEmitsMaskSuffix (.ipv6 words 128 false) = false ∧
    pgInetEmitsMaskSuffix (.ipv4 b0 b1 b2 b3 bits true) = true ∧
    pgInetEmitsMaskSuffix (.ipv6 words bits true) = true ∧
    (bits < 32 → pgInetEmitsMaskSuffix (.ipv4 b0 b1 b2 b3 bits false) = true) ∧
    (bits < 128 → pgInetEmitsMaskSuffix (.ipv6 words bits false) = true) := by
  refine ⟨rfl, rfl, rfl, rfl, ?_, ?_⟩
  · intro hLt
    simp [pgInetEmitsMaskSuffix, pgInetIsCidr, pgInetBits, pgInetMaxBits, hLt]
  · intro hLt
    simp [pgInetEmitsMaskSuffix, pgInetIsCidr, pgInetBits, pgInetMaxBits, hLt]

/-- Theorem 6: PostgreSQL IPv4 `INET`/`CIDR` binary encode/decode round-trip is exact
for every valid address and prefix length `bits <= 32`. -/
theorem pg_ipv4_binary_roundtrip
    (b0 b1 b2 b3 : UInt8) (bits : Nat) (isCidr : Bool) (hBits : bits ≤ 32) :
    ∃ raw,
      encodePgIpv4Bytes b0 b1 b2 b3 bits isCidr = some raw ∧
      decodePgIpv4Bytes raw = some (.ipv4 b0 b1 b2 b3 bits isCidr) := by
  have hMod : (UInt8.ofNat bits).toNat = bits := by
    simp
    omega
  refine ⟨[2, UInt8.ofNat bits, if isCidr then 1 else 0, 4, b0, b1, b2, b3], ?_, ?_⟩
  · simp [encodePgIpv4Bytes, hBits]
  · cases isCidr <;> simp [decodePgIpv4Bytes, hMod, hBits]

/-- Theorem 7: `DurationField` microsecond decoding always yields a normalized
`PyTimeDelta` (`0 <= seconds < 86400`, `0 <= microseconds < 1000000`) whose total
microseconds equal the input `totalUs` identically for positive, zero, and negative values. -/
theorem decodeMicrosToDelta_normalized_and_inverse (totalUs : Int) :
    pyTimeDeltaNormalized (decodeMicrosToDelta totalUs) ∧
    durationToMicros (decodeMicrosToDelta totalUs) = totalUs := by
  unfold decodeMicrosToDelta pyTimeDeltaNormalized durationToMicros microsPerDay microsPerSec
  simp only
  omega

/-- Theorem 8: Round-trip preservation of every normalized `PyTimeDelta` through
microsecond serialization and wire decoding (`decodeMicrosToDelta (durationToMicros td) = td`). -/
theorem decodeMicrosToDelta_durationToMicros
    (td : PyTimeDelta) (hNorm : pyTimeDeltaNormalized td) :
    decodeMicrosToDelta (durationToMicros td) = td := by
  cases td with
  | mk d s u =>
    unfold pyTimeDeltaNormalized at hNorm
    simp only at hNorm
    unfold decodeMicrosToDelta durationToMicros microsPerDay microsPerSec
    simp only
    congr 1 <;> omega

/-- Theorem 9: PostgreSQL `INTERVAL (days, timeUs, months = 0)` decoding agrees identically
with total-microsecond `DurationField` decoding. -/
theorem pg_interval_zero_months_eq_micros (days : Int) (timeUs : Int) :
    decodePgInterval days timeUs 0 = decodeMicrosToDelta (days * microsPerDay + timeUs) := by
  have hZero : monthDaysExpansion 0 = 0 := rfl
  unfold decodePgInterval decodeMicrosToDelta microsPerDay microsPerSec
  rw [hZero]
  simp only
  congr 1 <;> omega

/-- Theorem 10: PostgreSQL pipelined `BEGIN` + query produces the exact same transaction
state and query result as sequential `ensure_tx_started()` + `query()`, including setting
`inTx = true` whenever `BEGIN` succeeds and the pipelined query errors. -/
theorem pg_pipelined_eq_sequential (st : PgWireTxState) (outcome : PgBeginQueryOutcome) :
    stepPgPipelined st outcome = stepPgSequential st outcome := by
  cases st with
  | mk ac tx =>
    cases ac <;> cases tx <;> cases outcome <;> rfl

theorem pg_pipelined_error_marks_in_tx (errCode : Nat) :
    (stepPgPipelined { autocommit := false, inTx := false } (.beginOkQueryErr errCode)).1.inTx =
      true ∧
    (stepPgPipelined { autocommit := false, inTx := false } (.beginErr errCode)).1.inTx =
      false := by
  exact ⟨rfl, rfl⟩

/-- Theorem 11: SQLite DB-API statement cache hygiene: cacheable and cache-invalidating
SQL keywords are strictly disjoint, and every invalidating DDL (`DROP`, `ALTER`, `DETACH`,
`VACUUM`) flushes the prepared-statement cache completely. -/
theorem sqlite_stmt_cache_disjoint_and_flush
    (cache : List String) (kind : SqliteStmtKind) (sql : String) :
    ¬ (isCacheableSqliteStmt kind = true ∧ invalidatesSqliteCache kind = true) ∧
    (invalidatesSqliteCache kind = true → stepSqliteStmtCache cache kind sql = []) := by
  constructor
  · cases kind <;> decide
  · intro hInv
    simp [stepSqliteStmtCache, hInv]

/-- Theorem 12: Fast SQLite transaction and savepoint control operations (`begin`,
`savepoint`, `rollbackToSavepoint`, `releaseSavepoint`, `commit`, `rollback`) produce the
exact same `UnifiedSessionState` as standard DB-API execution and preserve well-formedness
across nested savepoint rollback and commit cycles. -/
theorem fast_control_savepoint_and_commit_sound
    (st : UnifiedSessionState) (sid : String) (outerRows innerRows : List Row) :
    let st1 := applyUnifiedWrite (stepFastControl st .beginTx) outerRows
    let st2 := stepFastControl st1 (.savepoint sid)
    let st3 := applyUnifiedWrite st2 innerRows
    let st4 := stepFastControl st3 (.rollbackToSavepoint sid)
    let st5 := stepFastControl st4 (.releaseSavepoint sid)
    let st6 := stepFastControl st5 .commit
    st6.committed = outerRows ∧
    observeUnifiedWire st6 = outerRows ∧
    observeUnifiedDjango st6 = outerRows ∧
    st6.inTransaction = false ∧
    st6.savepoints = [] ∧
    unifiedSessionWellFormed st6 := by
  simp [stepFastControl, fastControlToUnifiedTxOp, stepUnifiedTxOp, beginUnifiedTx,
    applyUnifiedWrite, createUnifiedSavepoint, rollbackToUnifiedSavepoint, rollbackSavepointStack,
    releaseUnifiedSavepoint, releaseSavepointStack, commitUnifiedTx, observeUnifiedWire,
    observeUnifiedDjango, unifiedSessionWellFormed]

/-- Theorem 13: Storing schema metadata on a class-local attribute adds zero entries to
module-level global roots, so temporary models created during migrations remain collectible. -/
theorem class_local_schema_cache_adds_no_global_roots
    (h : SchemaCacheHeap) (modelId schemaId : Nat) :
    (storeClassLocalSchema h modelId schemaId).globalRoots = h.globalRoots ∧
    (storeClassLocalSchema h modelId schemaId).classLocalAttr modelId = some schemaId := by
  simp [storeClassLocalSchema]

end Stochelo
