import Stochelo.ShadowMode

namespace Stochelo

/-- Theorem 1: In shadow/canary mode (`returnNative = false`), the returned query result
is unconditionally identical to stock Django regardless of native result or native error. -/
theorem shadowMode_always_returns_stock [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (stockRes nativeRes : QueryOutcome α)
    (st : ShadowStats)
    (hCanary : cfg.returnNative = false) :
    (evalShadowStep cfg draw stockRes nativeRes st).returned = stockRes := by
  unfold evalShadowStep
  split <;> simp [hCanary]

/-- Theorem 2: Whenever a query is sampled and native output differs from stock output
(including when native raises an error while stock succeeds), mismatch count increments
by 1 and `detectedMismatch` is `true`. -/
theorem shadowMode_detects_every_mismatch [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (stockRes nativeRes : QueryOutcome α)
    (st : ShadowStats)
    (hSampled : shouldSample cfg.enabled cfg.sampleRateBps draw = true)
    (hDiff : nativeRes ≠ stockRes) :
    (evalShadowStep cfg draw stockRes nativeRes st).stats.mismatched = st.mismatched + 1 ∧
    (evalShadowStep cfg draw stockRes nativeRes st).detectedMismatch = true := by
  have hDec : decide (nativeRes = stockRes) = false := decide_eq_false hDiff
  simp [evalShadowStep, hSampled, hDec]

/-- Theorem 3: When a sampled query succeeds on stock Django but fails on the native path,
both `mismatched` and `nativeErrors` increment by 1 and `detectedMismatch` is `true`. -/
theorem shadowMode_detects_native_error_mismatch [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (v : α)
    (errMsg : String)
    (st : ShadowStats)
    (hSampled : shouldSample cfg.enabled cfg.sampleRateBps draw = true) :
    (evalShadowStep cfg draw (.ok v) (.err errMsg) st).stats.mismatched = st.mismatched + 1 ∧
    (evalShadowStep cfg draw (.ok v) (.err errMsg) st).stats.nativeErrors = st.nativeErrors + 1 ∧
    (evalShadowStep cfg draw (.ok v) (.err errMsg) st).detectedMismatch = true := by
  simp [evalShadowStep, QueryOutcome.isErr, hSampled]

/-- Theorem 4: When native output equals stock output, mismatch count never increments
and `detectedMismatch` is `false`. -/
theorem shadowMode_zero_mismatch_on_equiv [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (res : QueryOutcome α)
    (st : ShadowStats) :
    (evalShadowStep cfg draw res res st).stats.mismatched = st.mismatched ∧
    (evalShadowStep cfg draw res res st).detectedMismatch = false := by
  unfold evalShadowStep
  split <;> simp

/-- Theorem 5: Sampling rate `0` never samples any query, for any random draw. -/
theorem shadowMode_rate_zero_never_samples (enabled : Bool) (draw : Nat) :
    shouldSample enabled 0 draw = false := by
  simp [shouldSample]

/-- Theorem 6: Sampling rate `1.0` (`SHADOW_RATE_SCALE`) always samples every uniform
draw `draw < SHADOW_RATE_SCALE` when enabled. -/
theorem shadowMode_rate_one_always_samples (draw : Nat) (hDraw : draw < SHADOW_RATE_SCALE) :
    shouldSample true SHADOW_RATE_SCALE draw = true := by
  simp [shouldSample, hDraw]

/-- Theorem 7: Every sampled call increments `checked` by 1 and classifies the check
into exactly one of `matched` or `mismatched`. -/
theorem shadowMode_preserves_total_count [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (stockRes nativeRes : QueryOutcome α)
    (st : ShadowStats)
    (hSampled : shouldSample cfg.enabled cfg.sampleRateBps draw = true) :
    (evalShadowStep cfg draw stockRes nativeRes st).stats.checked = st.checked + 1 ∧
    (evalShadowStep cfg draw stockRes nativeRes st).stats.matched +
      (evalShadowStep cfg draw stockRes nativeRes st).stats.mismatched =
      st.matched + st.mismatched + 1 := by
  unfold evalShadowStep
  simp only [hSampled, ↓reduceIte]
  by_cases hEq : nativeRes = stockRes
  · simp [hEq]
    omega
  · simp [hEq]
    omega

/-- Theorem 8: Even when `returnNative = true`, a sampled native error falls back
to returning `stockRes` rather than propagating the native failure. -/
theorem shadowMode_returnNative_recovers_on_native_error [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (stockRes : QueryOutcome α)
    (errMsg : String)
    (st : ShadowStats)
    (hSampled : shouldSample cfg.enabled cfg.sampleRateBps draw = true) :
    (evalShadowStep cfg draw stockRes (.err errMsg) st).returned = stockRes := by
  unfold evalShadowStep
  cases cfg.returnNative <;> simp [hSampled]

/-- Theorem 9: The reentrancy guard unconditionally suppresses sampling during
nested shadow evaluation (`inShadow = true`), preventing infinite recursion. -/
theorem shadowMode_reentrancy_blocks_nested_sampling (cfg : ShadowConfig) (draw : Nat) :
    shouldSampleGuarded cfg draw true = false := by
  rfl

/-- Theorem 10: Across any finite trace of query executions, `evalShadowTrace`
preserves the accounting invariant `checked = matched + mismatched` and
`nativeErrors <= checked`. -/
theorem shadowMode_trace_preserves_invariant [DecidableEq α]
    (cfg : ShadowConfig)
    (events : List (Nat × QueryOutcome α × QueryOutcome α))
    (init : ShadowStats)
    (hInv : shadowStatsInvariant init) :
    shadowStatsInvariant (evalShadowTrace cfg events init) := by
  induction events generalizing init with
  | nil => exact hInv
  | cons ev rest ih =>
    rcases ev with ⟨draw, stockRes, nativeRes⟩
    unfold evalShadowTrace
    simp only [List.foldl_cons]
    apply ih
    rcases hInv with ⟨hSum, hErr⟩
    unfold evalShadowStep shadowStatsInvariant
    split
    · by_cases hEq : nativeRes = stockRes <;> cases nativeRes.isErr <;> simp [hEq] <;> omega
    · exact ⟨hSum, hErr⟩

end Stochelo
