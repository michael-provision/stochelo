import Stochelo.Wave15PgProdHardening

namespace Stochelo.Wave15PgProd

/-!
# Wave 15 Machine-Checked Proofs (`Wave15PgProdHardeningProofs.lean`)

22 machine-checked theorems covering all Wave 15 Branch 1 PostgreSQL production
hardening invariants (complete proofs, standard axioms only):
1.  `strict_modes_never_allow_plaintext_fallback`
2.  `strict_modes_never_connect_plaintext`
3.  `strict_modes_reject_plain_only_server`
4.  `verifyFull_implies_ca_and_hostname`
5.  `verifyFull_accepts_only_matching_ca_cert`
6.  `verifyCa_implies_ca_and_no_hostname`
7.  `verifyCa_accepts_host_mismatch_rejects_untrusted`
8.  `require_with_root_cert_verifies_ca_without_hostname`
9.  `require_without_root_cert_accepts_any_tls_cert`
10. `disable_never_attempts_tls_or_connects_tls`
11. `prefer_upgrades_when_ssl_supported_and_falls_back_when_plain`
12. `allow_prefers_plaintext_and_upgrades_when_ssl_required`
13. `unix_socket_connects_plaintext_across_all_modes`
14. `disabled_threshold_never_prepares`
15. `disabled_threshold_zero_named_after_any_n`
16. `threshold_after_transitions_iff_hits_ge_k`
17. `threshold_zero_prepares_on_first_call`
18. `threshold_k_zero_named_up_to_k_calls`
19. `threshold_k_prepares_on_k_plus_1_call`
20. `reset_cache_clears_named_and_hits_and_restarts_threshold`
21. `unusable_on_closed_dead_errored_aborted_or_failed_ping`
22. `healthy_idle_usable_and_terminated_forces_reconnect_to_healthy`
-/

/-! ### Part 1: TLS Mode Decision Lattice Proofs -/

theorem strict_modes_never_allow_plaintext_fallback (m : SslMode)
    (hStrict : requiresTls m = true) :
    allowsPlaintextFallback m = false := by
  cases m <;> simp_all [requiresTls, allowsPlaintextFallback]

theorem strict_modes_never_connect_plaintext
    (m : SslMode)
    (hasRootCert : Bool)
    (srv : ServerSslPolicy)
    (cert : CertOutcome)
    (hStrict : requiresTls m = true) :
    evalTcpConnect m hasRootCert srv cert ≠ .connectedPlaintext := by
  cases m <;> cases srv <;> cases hasRootCert <;> cases cert <;>
    simp_all [requiresTls, evalTcpConnect, certAccepted, verifiesHostname, verifiesCa]

theorem strict_modes_reject_plain_only_server
    (m : SslMode)
    (hasRootCert : Bool)
    (cert : CertOutcome)
    (hStrict : requiresTls m = true) :
    evalTcpConnect m hasRootCert .plainOnly cert = .rejected := by
  cases m <;> simp_all [requiresTls, evalTcpConnect]

theorem verifyFull_implies_ca_and_hostname (m : SslMode)
    (hHost : verifiesHostname m = true) :
    m = .verifyFull ∧ ∀ hasRootCert, verifiesCa hasRootCert m = true ∧ requiresTls m = true := by
  cases m <;> simp_all [verifiesHostname, verifiesCa, requiresTls]

theorem verifyFull_accepts_only_matching_ca_cert
    (hasRootCert : Bool)
    (srv : ServerSslPolicy)
    (hSsl : srv ≠ .plainOnly) :
    evalTcpConnect .verifyFull hasRootCert srv .validHostMatch = .connectedTls ∧
    evalTcpConnect .verifyFull hasRootCert srv .validHostMismatch = .rejected ∧
    evalTcpConnect .verifyFull hasRootCert srv .untrustedCa = .rejected := by
  cases srv <;> cases hasRootCert <;>
    simp_all [evalTcpConnect, certAccepted, verifiesHostname]

theorem verifyCa_implies_ca_and_no_hostname (hasRootCert : Bool) :
    verifiesCa hasRootCert .verifyCa = true ∧
    verifiesHostname .verifyCa = false ∧
    requiresTls .verifyCa = true := by
  cases hasRootCert <;> decide

theorem verifyCa_accepts_host_mismatch_rejects_untrusted
    (hasRootCert : Bool)
    (srv : ServerSslPolicy)
    (hSsl : srv ≠ .plainOnly) :
    evalTcpConnect .verifyCa hasRootCert srv .validHostMatch = .connectedTls ∧
    evalTcpConnect .verifyCa hasRootCert srv .validHostMismatch = .connectedTls ∧
    evalTcpConnect .verifyCa hasRootCert srv .untrustedCa = .rejected := by
  cases srv <;> cases hasRootCert <;>
    simp_all [evalTcpConnect, certAccepted, verifiesHostname, verifiesCa]

theorem require_with_root_cert_verifies_ca_without_hostname :
    verifiesCa true .require = true ∧
    verifiesHostname .require = false ∧
    evalTcpConnect .require true .sslRequired .validHostMismatch = .connectedTls ∧
    evalTcpConnect .require true .sslRequired .untrustedCa = .rejected := by
  decide

theorem require_without_root_cert_accepts_any_tls_cert (cert : CertOutcome) :
    verifiesCa false .require = false ∧
    evalTcpConnect .require false .sslRequired cert = .connectedTls ∧
    evalTcpConnect .require false .plainOnly cert = .rejected := by
  cases cert <;> decide

theorem disable_never_attempts_tls_or_connects_tls
    (hasRootCert : Bool)
    (srv : ServerSslPolicy)
    (cert : CertOutcome) :
    attemptsTls .disable = false ∧
    evalTcpConnect .disable hasRootCert srv cert ≠ .connectedTls := by
  cases srv <;> simp [attemptsTls, evalTcpConnect]

theorem prefer_upgrades_when_ssl_supported_and_falls_back_when_plain
    (hasRootCert : Bool)
    (cert : CertOutcome) :
    evalTcpConnect .prefer hasRootCert .plainOnly cert = .connectedPlaintext ∧
    evalTcpConnect .prefer hasRootCert .sslOptional cert = .connectedTls ∧
    evalTcpConnect .prefer hasRootCert .sslRequired cert = .connectedTls := by
  cases hasRootCert <;> cases cert <;> decide

theorem allow_prefers_plaintext_and_upgrades_when_ssl_required (cert : CertOutcome) :
    evalTcpConnect .allow false .plainOnly cert = .connectedPlaintext ∧
    evalTcpConnect .allow false .sslOptional cert = .connectedPlaintext ∧
    evalTcpConnect .allow false .sslRequired cert = .connectedTls := by
  cases cert <;> decide

theorem unix_socket_connects_plaintext_across_all_modes (m : SslMode) :
    evalUnixConnect m = .connectedPlaintext := by
  rfl

/-! ### Part 2: Prepared Statement Threshold Policy Proofs -/

theorem disabled_threshold_never_prepares (hits : Nat) :
    shouldPrepare .disabled hits = false := by
  rfl

private theorem execN_disabled_invariant (n : Nat) (st : StmtCacheState)
    (hZero : st.namedCount = 0) :
    (execN .disabled n st).namedCount = 0 := by
  induction n generalizing st with
  | zero => exact hZero
  | succ m ih =>
    simp only [execN, stepExec, shouldPrepare, hZero]
    exact ih { hits := st.hits + 1, namedCount := 0 } rfl

theorem disabled_threshold_zero_named_after_any_n (n : Nat) :
    (execN .disabled n emptyCache).namedCount = 0 := by
  exact execN_disabled_invariant n emptyCache rfl

theorem threshold_after_transitions_iff_hits_ge_k (k hits : Nat) :
    shouldPrepare (.after k) hits = true ↔ hits ≥ k := by
  simp [shouldPrepare]

private theorem execN_stays_prepared (th : PrepareThreshold) (n : Nat) (st : StmtCacheState)
    (hOne : st.namedCount = 1) :
    (execN th n st).namedCount = 1 := by
  induction n generalizing st with
  | zero => exact hOne
  | succ m ih =>
    simp only [execN, stepExec, hOne]
    exact ih st hOne

theorem threshold_zero_prepares_on_first_call (n : Nat) :
    (execN (.after 0) (n + 1) emptyCache).namedCount = 1 := by
  simp only [execN, stepExec, emptyCache, shouldPrepare, ge_iff_le, Nat.zero_le, decide_true]
  exact execN_stays_prepared (.after 0) n { hits := 0, namedCount := 1 } rfl

private theorem execN_below_threshold (k n h : Nat) (hle : h + n ≤ k) :
    execN (.after k) n { hits := h, namedCount := 0 } = { hits := h + n, namedCount := 0 } := by
  induction n generalizing h with
  | zero => simp [execN]
  | succ m ih =>
    have hlt : ¬(h ≥ k) := by omega
    have hDec : decide (h ≥ k) = false := decide_eq_false hlt
    simp [execN, stepExec, shouldPrepare, hDec]
    have hNext : (h + 1) + m ≤ k := by omega
    have hEq := ih (h + 1) hNext
    have hAdd : h + 1 + m = h + (m + 1) := by omega
    rw [hEq, hAdd]

theorem threshold_k_zero_named_up_to_k_calls (k n : Nat) (hle : n ≤ k) :
    (execN (.after k) n emptyCache).namedCount = 0 := by
  have h0 : 0 + n ≤ k := by omega
  have hEq := execN_below_threshold k n 0 h0
  simp only [emptyCache]
  rw [hEq]

private theorem execN_add (th : PrepareThreshold) (a b : Nat) (st : StmtCacheState) :
    execN th (a + b) st = execN th b (execN th a st) := by
  induction a generalizing st with
  | zero => simp [execN]
  | succ m ih =>
    have h1 : m + 1 + b = (m + b) + 1 := by omega
    rw [h1]
    simp only [execN]
    exact ih (stepExec th st)

theorem threshold_k_prepares_on_k_plus_1_call (k : Nat) :
    (execN (.after k) (k + 1) emptyCache).namedCount = 1 := by
  rw [execN_add]
  have hBelow : execN (.after k) k emptyCache = { hits := k, namedCount := 0 } := by
    have h0 : 0 + k ≤ k := by omega
    have hEq := execN_below_threshold k k 0 h0
    simpa [emptyCache] using hEq
  rw [hBelow]
  simp [execN, stepExec, shouldPrepare]

theorem reset_cache_clears_named_and_hits_and_restarts_threshold (st : StmtCacheState) (k : Nat) :
    resetCache st = emptyCache ∧
    (execN (.after k) k (resetCache st)).namedCount = 0 ∧
    (execN (.after k) (k + 1) (resetCache st)).namedCount = 1 := by
  refine ⟨rfl, ?_, ?_⟩
  · exact threshold_k_zero_named_up_to_k_calls k k (Nat.le_refl k)
  · exact threshold_k_prepares_on_k_plus_1_call k

/-! ### Part 3: Connection Health and Usability Proofs -/

theorem unusable_on_closed_dead_errored_aborted_or_failed_ping (s : SessionHealth) :
    (s.clientOpen = false → isUsable s = false) ∧
    (s.taskAlive = false → isUsable s = false) ∧
    (s.ioErrored = true → isUsable s = false) ∧
    (s.txAborted = true → isUsable s = false) ∧
    (s.pingOk = false → isUsable s = false) := by
  rcases s with ⟨co, ta, ioe, txa, po⟩
  cases co <;> cases ta <;> cases ioe <;> cases txa <;> cases po <;> decide

theorem healthy_idle_usable_and_terminated_forces_reconnect_to_healthy (s : SessionHealth) :
    isUsable reconnectFresh = true ∧
    onHealthCheck true false reconnectFresh = .reuse ∧
    isUsable (terminateBackend s) = false ∧
    onHealthCheck true false (terminateBackend s) = .closeAndReconnect ∧
    (isUsable s = false → onHealthCheck true false s = .closeAndReconnect) := by
  rcases s with ⟨co, ta, ioe, txa, po⟩
  cases co <;> cases ta <;> cases ioe <;> cases txa <;> cases po <;> decide

#print axioms strict_modes_never_allow_plaintext_fallback
#print axioms strict_modes_never_connect_plaintext
#print axioms verifyFull_implies_ca_and_hostname
#print axioms verifyCa_accepts_host_mismatch_rejects_untrusted
#print axioms disable_never_attempts_tls_or_connects_tls
#print axioms disabled_threshold_zero_named_after_any_n
#print axioms threshold_after_transitions_iff_hits_ge_k
#print axioms threshold_k_zero_named_up_to_k_calls
#print axioms threshold_k_prepares_on_k_plus_1_call
#print axioms reset_cache_clears_named_and_hits_and_restarts_threshold
#print axioms unusable_on_closed_dead_errored_aborted_or_failed_ping
#print axioms healthy_idle_usable_and_terminated_forces_reconnect_to_healthy

end Stochelo.Wave15PgProd
