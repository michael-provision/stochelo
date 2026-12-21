namespace Stochelo

/-- Fixed-point basis-point scale for shadow sampling rates (`0` = 0.0%, `10000` = 100.0%). -/
def SHADOW_RATE_SCALE : Nat := 10000

/-- Outcome of executing a query on either stock Django or Stochelo native runtime. -/
inductive QueryOutcome (α : Type) where
  | ok (val : α)
  | err (msg : String)
  deriving DecidableEq, Repr

/-- Configuration for shadow / canary verification mode. -/
structure ShadowConfig where
  enabled : Bool
  sampleRateBps : Nat
  returnNative : Bool := false
  deriving DecidableEq, Repr

/-- Cumulative telemetry counters maintained by shadow verification mode. -/
structure ShadowStats where
  checked : Nat := 0
  matched : Nat := 0
  mismatched : Nat := 0
  nativeErrors : Nat := 0
  deriving DecidableEq, Repr

/-- Result of a single query execution under shadow / canary mode. -/
structure ShadowStepResult (α : Type) where
  returned : QueryOutcome α
  stats : ShadowStats
  detectedMismatch : Bool
  deriving DecidableEq, Repr

/-- Sampling gate: returns `true` iff shadow mode is enabled and `draw < sampleRateBps`.
For uniform draws `draw < SHADOW_RATE_SCALE`, `sampleRateBps = 0` never samples
and `sampleRateBps = SHADOW_RATE_SCALE` always samples. -/
def shouldSample (enabled : Bool) (sampleRateBps : Nat) (draw : Nat) : Bool :=
  enabled && decide (draw < sampleRateBps)

/-- Reentrancy-guarded sampling gate: suppresses sampling when already inside
a shadow comparison call (`inShadow = true`). -/
def shouldSampleGuarded (cfg : ShadowConfig) (draw : Nat) (inShadow : Bool) : Bool :=
  !inShadow && shouldSample cfg.enabled cfg.sampleRateBps draw

/-- Check whether an execution outcome is an error. -/
def QueryOutcome.isErr : QueryOutcome α → Bool
  | .ok _ => false
  | .err _ => true

/-- Single-step shadow / canary transition semantics.
When sampled, both stock and native outcomes are compared, counters are updated,
and stock is returned unconditionally when `cfg.returnNative = false` (or whenever
native raises an error). When not sampled, telemetry counters remain unchanged. -/
def evalShadowStep [DecidableEq α]
    (cfg : ShadowConfig)
    (draw : Nat)
    (stockRes nativeRes : QueryOutcome α)
    (st : ShadowStats) : ShadowStepResult α :=
  if shouldSample cfg.enabled cfg.sampleRateBps draw then
    let isMatch := decide (nativeRes = stockRes)
    let isNativeErr := nativeRes.isErr
    let nextStats : ShadowStats := {
      checked := st.checked + 1
      matched := st.matched + (if isMatch then 1 else 0)
      mismatched := st.mismatched + (if isMatch then 0 else 1)
      nativeErrors := st.nativeErrors + (if isNativeErr then 1 else 0)
    }
    let chosen :=
      if cfg.returnNative then
        match nativeRes with
        | .ok v => .ok v
        | .err _ => stockRes
      else
        stockRes
    { returned := chosen, stats := nextStats, detectedMismatch := !isMatch }
  else
    let chosen := if cfg.returnNative then nativeRes else stockRes
    { returned := chosen, stats := st, detectedMismatch := false }

/-- Execute a trace of `(draw, stockRes, nativeRes)` events under shadow verification. -/
def evalShadowTrace [DecidableEq α]
    (cfg : ShadowConfig)
    (events : List (Nat × QueryOutcome α × QueryOutcome α))
    (init : ShadowStats) : ShadowStats :=
  events.foldl (fun st (draw, stockRes, nativeRes) =>
    (evalShadowStep cfg draw stockRes nativeRes st).stats) init

/-- Accounting invariant: every checked execution is classified into exactly one
of `matched` or `mismatched`, and native error count never exceeds checked count. -/
def shadowStatsInvariant (st : ShadowStats) : Prop :=
  st.checked = st.matched + st.mismatched ∧ st.nativeErrors ≤ st.checked

end Stochelo
