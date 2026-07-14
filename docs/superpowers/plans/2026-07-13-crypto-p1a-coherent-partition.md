# Crypto P1a — Coherent Scalar-Bracket Partition (Option B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
>
> **Revision 2 (2026-07-13):** hardened after a 7-leg expert-panel review of Rev 1. Changes: Task 1 now LEADS with a feature-purity audit (unanimous CRITICAL — synthetic-strike feature poisoning); Task 6 baseline corrected from the wrong `1/M` to the true uniform RPS `(M²−1)/(6M)` + a skill score + a beat-current-v16b check; the Task-3 memo key gains `vol`; a `[0,1]` clip is added before PAVA; the recorded clamp becomes a micro-clamp with renormalize-at-sizing; Task 2 sources the CANONICAL settlement ladder; provenance enriched.

**Goal:** Make `CryptoPredictionModel.predict_full` emit a **coherent** scalar-bracket partition (per-event bracket P(YES) sum to ~1) derived from the model's OWN P(S>b) signal, isotonic-regularized via the existing `event_ladder.band_probabilities`, so the crypto RPS gate (Σp≈0.01 firewall) admits complete ladders instead of dropping ~98% of them.

**Architecture:** Today `predict_full` splits the partition across two distributions — `price_between` → BS lognormal band; tails (`price_above`/`price_below`) → the discriminative XGBoost P(S>K). Two distributions under one event ⇒ Σp≠1. **Option B (panel-unanimous):** evaluate the model's OWN P(S>b) at every event boundary, PAVA-regularize (inside `band_probabilities`), read each bracket off the telescoping ladder. Coherent by construction; PAVA preserves v16b's (possibly poor) calibration so RPS honestly scores it — never substitute a lognormal/SVI density under v16b's identity (rejected Option A). Both ledger writers (`directional`/`signal_ensemble` and the in-process `shadow_forecaster`) call this same `predict_full`, so fixing it fixes both under their own identities.

**Tech Stack:** Python; `src/sibyl/domains/crypto/{model.py, event_ladder.py, bracket_scan.py, features/extractor.py}`; existing `band_probabilities`/PAVA; XGBoost predict path.

## Global Constraints

- **Fail-soft, never block the trade path.** Any failure (feature impurity guard trips, event un-assemblable, `p_above` raises) falls back to the CURRENT per-contract behaviour; the event then stays incoherent and is dropped by the firewall (honestly INSUFFICIENT). No exception escapes `predict_full`.
- **`p_above` must be a PURE function of `(asset, spot, vol, tte, strike)` + strike-independent global context.** It may NOT depend on any per-contract live state (order book, volume, open interest, contract_id, listing time). This is the #1 correctness prerequisite (Task 1); if the extractor mixes contract-state into the score, the coherent partition is coherent-but-poisoned.
- **One `(spot, vol, tte)` snapshot per event.** All boundaries of one event MUST use the identical spot/vol/tte or the ladder stops telescoping. The memo key includes ALL of `(event, spot, vol, tte)`.
- **Validity clip before PAVA, micro-clamp on record, renormalize at sizing.** Raw `p_above` is clipped to `[0,1]` before PAVA (PAVA assumes bounded input). The RECORDED forecast_prob is micro-clamped to `[1e-6, 1-1e-6]` (avoids `log(0)` in Brier/log-loss) — NOT the old `[0.01,0.99]` trading floor. Any per-leg floor at Kelly/sizing is followed by a RENORMALIZE so the sized book still sums to 1.
- **Score the CANONICAL settlement ladder, trade a subset.** `band_probabilities` runs over the full bounded event ladder (one `less`, all `between`, one `greater` — the canonical Kalshi settlement brackets), and ALL legs are recorded. `select_event_ladder`'s `cap_between` is a downstream TRADE filter only, applied after probabilities exist; it never restricts what is scored/recorded.
- **Honest provenance.** Every coherently-scored result carries `band_prob_method="xgb_pava"` + the snapshot `(spot,vol,tte,ts)` + the boundary list + `pava_n_violations` + (on fallback) `fallback_reason`.
- **Scope split.** P1a fixes events with a COMPLETE bounded ladder (~154 OVER events, Σp≈2.1→~1). Events missing a tail (~112 UNDER, Σp≈0.18) telescope to <1 and stay dropped — that is **P1b** (recording completeness), out of scope here.
- **Observe/paper only** ($0 live, ADR-021). Coherent ≠ calibrated: the acceptance test is the Task-6 RPS SKILL score on settled events, not Σp.
- **No new registry version.** Same `crypto_v16b` identity; the provenance stamp distinguishes the derivation method.

---

## File Structure

- Modify `model.py` — `_raw_p_above` (shared, pure), `_p_above_provider`, `_coherent_partition_for_event`, `self._ladder_cache`, the event-aware `predict_full` branch + snapshot, micro-clamp on record.
- Possibly modify `features/extractor.py` — a `boundary_features(spot, vol, tte, strike, ctx)` path if the audit (Task 1 Step 0) finds the full extractor is not strike-pure.
- Reuse `event_ladder.py::band_probabilities` (no change).
- Modify `bracket_scan.py` — `canonical_event_ladder(event_ticker)` accessor (full, pre-cap).
- Tests: `tests/unit/domains/crypto/test_coherent_partition.py` (new).

---

### Task 1: Pure, strike-parameterizable `p_above(b)` — AUDIT FIRST

**Files:** Modify `model.py` (+ maybe `features/extractor.py`); Test `tests/unit/domains/crypto/test_coherent_partition.py`.

**Interfaces:**
- Produces: `_raw_p_above(self, *, asset, spot, vol, tte, strike, context) -> float | None` — the model's OWN P(S>strike) in `[0,1]`, PURE in the audited sense, `None` on failure.
- Produces: `_p_above_provider(self, *, asset, spot, vol, tte, context) -> Callable[[float], float]` — closes over one snapshot; `p_above(b)` calls `_raw_p_above`, clips to `[0,1]`, memoizes per `b`.

- [ ] **Step 0 (BLOCKING — the panel's unanimous CRITICAL): feature-purity audit.** Enumerate every feature the XGBoost path consumes for a tail (`price_above`) contract. Classify each as (a) derivable from `(asset, spot, vol, tte, strike)` + strike-independent global context (macro/on-chain/time), or (b) per-contract live state (order book, volume, OI, contract_id, listing/expiry-of-that-contract). Write the classification into the PR. **Decision gate:** if ANY (b) feature has non-trivial importance, `_raw_p_above` must NOT synthesize a `ContractMetadata` and re-run the monolithic extractor; instead compute only (a) directly and impute (b) to the training-set default/mean the model was trained to treat as missing. If (b) features dominate importance, STOP — Option B is infeasible for interior strikes and the honest outcome is crypto-INSUFFICIENT + escalate to P2 (dist_model). Record the decision.
- [ ] **Step 1: failing test** — `_raw_p_above` is invariant to per-contract state: two calls with identical `(asset,spot,vol,tte,strike)` but different injected contract-state context return the SAME value (proves purity). Plus a monotone-ish shape test (P(S>low) ≥ P(S>high) on average, though non-monotonicity is allowed).
- [ ] **Step 2: run — FAIL.**
- [ ] **Step 3: implement** `_raw_p_above` (the audited pure path) + `_p_above_provider` (clip to `[0,1]`, memoize).
- [ ] **Step 4: telescoping test** — feed the provider to `band_probabilities` over a full stub ladder; `abs(prob_sum − 1) ≤ 0.01`; all probs in `[0,1]`.
- [ ] **Step 5: commit** `feat(crypto): pure strike-parameterizable p_above (audited) for coherent partition`.

---

### Task 2: Canonical (full, pre-cap) event ladder

**Files:** Modify `bracket_scan.py`; Test.

**Interfaces:**
- Produces: `canonical_event_ladder(event_ticker) -> list[dict]` — ALL scanned market dicts for the event (one `less`, all `between`, one `greater`), BEFORE `select_event_ladder`'s trade cap, so the partition is the full bounded settlement ladder. Empty ⇒ not scanned ⇒ caller falls back.

- [ ] **Step 1: failing test** — returns the full bounded ladder (both tails present, contiguous betweens); is a SUPERSET of `select_event_ladder(...)`.
- [ ] **Step 2: run — FAIL.**
- [ ] **Step 3: implement** — `[m for m in _SCANNED_MARKETS.values() if scalar_bracket_event_id(m["ticker"]) == event_ticker and m["strike_type"] in {"greater","less","between"}]`; assert the boundary set is contiguous or log `ladder_gap`.
- [ ] **Step 4: run — PASS.**
- [ ] **Step 5: commit** `feat(crypto): canonical_event_ladder (full pre-cap settlement ladder)`.

---

### Task 3: Event-aware `predict_full`, one snapshot, memoized on (event, spot, vol, tte)

**Files:** Modify `model.py`; Test.

**Interfaces:**
- Consumes: Task 1 `_p_above_provider`, Task 2 `canonical_event_ladder`, `band_probabilities`.
- Produces: `_coherent_partition_for_event(self, event_ticker, asset, spot, vol, tte, context) -> dict[str,float] | None`, memoized on `self._ladder_cache` keyed `(event_ticker, round(spot,2), round(vol,6), round(tte,6))` — **`vol` in the key** (panel HIGH: omitting it returns a stale partition on a vol move).

- [ ] **Step 1: failing test** — (a) every bracket leg of a scanned event returns its coherent prob and the event's legs sum to ~1; (b) a deep-ITM `less` tail returns ~0.99 and the far `greater` ~0.01 (calibrated by the ladder, not 0.846); (c) **snapshot consistency**: two legs of one event that would individually pick different vols get the SAME partition (one snapshot); (d) a vol change misses the cache and rebuilds.
- [ ] **Step 2: run — FAIL.**
- [ ] **Step 3: implement.** In `predict_full`, after spot sync, BEFORE the `price_between` early-return: if `metadata.contract_type in {price_between, price_above, price_below}` AND `canonical_event_ladder(event)≥2`: resolve ONE `(spot, vol, tte)` for the event (vol via the same priority `_predict_between` uses, resolved ONCE), call `_coherent_partition_for_event`; if it returns a dict containing this ticker, return `{probability: probs[ticker], confidence: f(pava_n_violations), model_type: "crypto_coherent_ladder", band_prob_method: "xgb_pava", ...}`. On `None`/missing ticker → fall through to current code unchanged (fail-soft).
- [ ] **Step 4: run — PASS** (+ full crypto/monitoring suites unaffected).
- [ ] **Step 5: commit** `feat(crypto): event-aware coherent partition in predict_full (Option B)`.

---

### Task 4: Enriched, honest provenance onto the ledger

**Files:** Modify `model.py` (result dict) + verify `execution/crypto_bracket_fields.py`/record path forwards the fields; Test (record-path assertion).

- [ ] **Step 1: failing test** — a coherent result carries `band_prob_method="xgb_pava"`, the snapshot `(spot,vol,tte,ts)`, `boundaries`, `pava_n_violations`; a fallback result carries `fallback_reason` and NOT `xgb_pava`.
- [ ] **Step 2: run — FAIL.**
- [ ] **Step 3: implement** the stamp; confirm passthrough to the alpha-ledger row (add the keys to the forwarded set if dropped).
- [ ] **Step 4: run — PASS.**
- [ ] **Step 5: commit** `feat(crypto): enriched band_prob provenance (method/snapshot/boundaries/violations)`.

---

### Task 5: Micro-clamp on record + renormalize at sizing (NOT a bare clamp-drop)

**Files:** Modify `model.py` (coherent path) + the crypto sizing/Kelly consumer; Test.

**Interfaces:** Consumes Task 3 result.

- [ ] **Step 1: failing tests** — (a) a genuine far-OTM bracket at 0.003 records 0.003 (not floored to 0.01) and the event still telescopes to ~1; (b) a bracket that PAVA flattens to exactly 0 records `1e-6` (NOT 0 — proves the micro-clamp prevents `log(0)`); (c) after the sizing floor is applied to a leg, the SIZED vector is renormalized to sum to 1 (independent per-leg flooring must not break Σ=1).
- [ ] **Step 2: run — FAIL.**
- [ ] **Step 3: implement** — coherent path records `min(max(p, 1e-6), 1-1e-6)`; scope this to `band_prob_method=="xgb_pava"`. At the Kelly/sizing consumer, floor-then-renormalize (shared helper). Remove the old `[0.01,0.99]` from the RECORD path only.
- [ ] **Step 4: run — PASS.**
- [ ] **Step 5: commit** `fix(crypto): micro-clamp recorded bracket probs + renormalize sized book`.

---

### Task 6: Live-DB coverage + RPS-SKILL honesty gate (corrected baseline)

**Files:** Add `scripts/verify_crypto_partition_coverage.py`.

- [ ] **Step 1:** the script recomputes the last-N settled crypto events through the new `predict_full` and reports, PER EVENT with `M` = that event's canonical bracket count:
  - **Coverage**: fraction with `|Σp−1| ≤ 0.01` (target: the ~154 complete-ladder events now pass, up from ~11).
  - **RPS skill (the ship gate)**: `RPS_uniform = (M²−1)/(6M)` per event (NOT `1/M`); `skill = 1 − RPS_model/RPS_uniform`; report mean skill + its SEM. SHIP requires `mean_skill − 1.96·SEM > 0` over `N ≥ 30` settled events.
  - **Beat-current check**: also score the CURRENT (pre-P1a, normalized-to-1) v16b partition's RPS on the same events; the new path must beat it (else the architectural change bought nothing).
  - **Tail spot-check**: the ETH 0.846 `less` tail → ~0 on a named event.
  - **Traded-subset diagnostic** (secondary, not a gate): RPS over just the `select_event_ladder` traded legs, so a good full-ladder RPS that hides poor near-money skill is visible.
- [ ] **Step 2:** run on gmk read-replica; PASTE all numbers into the PR.
  - If the RPS-skill gate FAILS (coherent-but-no-skill), STOP: keep crypto INSUFFICIENT at the first look and escalate to **P2** (score native `dist_model` as a parallel identity). Do NOT populate the gate with coherent noise.
- [ ] **Step 3: commit** `chore(crypto): partition coverage + RPS-skill verification script`.

---

### Task 7: PAVA / ladder edge-case tests (fail-soft proof)

**Files:** Test only.

- [ ] Single-boundary event (binary partition); all-equal raw `p_above` (flat → one bracket gets the mass, still sums to 1); duplicate boundaries (one `T` + one `B` at the same strike); extreme `p_above` (all ~0 / all ~1); an un-scanned event (fall-soft to current path). Each returns a VALID partition or falls back — never raises. Commit `test(crypto): coherent-partition edge cases`.

---

## Sequencing / ship decision

Order: **Task 2 → Task 1 (audit-first) → Task 5 → Task 3 → Task 4 → Task 7 → Task 6** (build the ladder + pure provider + clamp policy before the integration that depends on all three; verify last). Ship P1a only if Task 6's RPS-skill gate passes AND it beats current-v16b. Otherwise crypto stays honestly INSUFFICIENT and P2 (dist_model) is the path. P1b (record both tails for UNDER events) is a separate follow-up regardless.

## Self-Review notes
- The panel's unanimous CRITICAL (feature poisoning) is now a BLOCKING Step 0 with a stop-gate, not a perf follow-up.
- Baseline math corrected: uniform RPS is `(M²−1)/(6M)`, gate is a skill score with a CI margin + N≥30 + beat-current-v16b.
- `vol` added to the memo key; `[0,1]` clip before PAVA; micro-clamp (not `[0.01,0.99]` nor bare-drop) on record + renormalize at sizing.
- Full CANONICAL ladder is scored+recorded; the trade cap is a downstream filter only (no record/settle mismatch); traded-subset RPS reported as a diagnostic.
- Every task fails-soft; no task can break live crypto paper trading.

---

## Forward plan (Rev 3 — after the 7-leg panel consult + gmk substrate check, 2026-07-14)

**Core BUILT + proven** (branch `claude/crypto-p1a-plan-20260713`): event-aware coherent partition in `predict_full` (`_raw_p_above` reuses `_predict_ml` at a synthetic strike → `_p_above_provider` → `_coherent_partition_for_event` via `band_probabilities` PAVA → telescopes to ~1), micro-clamp on record, `band_prob_method=xgb_pava` provenance, fail-soft. 7/7 new tests incl. tail-earned-not-clamped; 102 crypto tests no-regress.

**Substrate check (gmk, live):**
- Crypto records robustly: ~1400–2000 rows/day, 26–48 events/day. Substrate healthy.
- **212 scoreable settled events in 7 days** (n_yes=1, avg 9.9 legs, 198 with both tails) vs 1 zero-YES → ample coverage; P1a converts these incoherent→coherent so the gate accrues fast.
- Crypto paper is `SIBYL_TRADE_APPROVAL_MODE=observe` → **no executed trades**, so the `predict_full` change is EFFECTIVELY record-only (mitigates the panel's #1 deploy-safety concern).

**Panel corrections adopted:**
1. **Record-only for the gate, not traded.** Mitigated here by observe-mode. IF crypto ever goes live, the coherent partition MUST become a record-only side-channel (distinct method/identity, one reader = the gate table) with trading on the legacy path until the soak validates skill.
2. **The Σp firewall validates COHERENCE, not SKILL.** A telescoping-but-uncalibrated partition passes the firewall and still accrues garbage RPS. Skill is measured by RPS on settled events, forward-only.
3. **Don't smuggle a skill prior from the unit tests** — they prove the partition is VALID, not GOOD. The soak from deploy onward is the FIRST skill measurement.

**Pre-registered Aug-19 decision framework (freeze NOW, per panel consensus):**
- **Model/code FREEZE** for the soak: model version + isotonic fit + `predict_full` commit immutable; any change restarts N. Stamp `model_version` + `code_commit` on every scored row.
- **N_min ≈ 100** settled events passing the Σp firewall (GLM floor 30–50 if accrual is thin; power-analyze δ against uniform variance). N < N_min at Aug-19 → INSUFFICIENT, extension date pre-set with the SAME criteria (no goalpost-moving).
- **Primary gate:** mean per-event RPS beats the uniform climatology `(M²−1)/(6M)` by margin δ, one-sided paired test (Wilcoxon), α=0.05.
- **Secondary DIAGNOSTIC (not a gate criterion — GLM):** vs the pre-P1a normalized-v16b RPS, on the common event set. Explains a result; doesn't decide it.
- **Tail-calibration sub-score** alongside RPS (reliability/PIT on the extreme brackets) — a coherent-but-miscalibrated tail must be visible, not hidden behind a passing firewall.
- Ship→INSUFFICIENT→revert logic: beat-uniform-with-power → evaluable; no-margin → stay INSUFFICIENT (that's "no skill on this construction," not a bug); RPS worse-than-uniform + broken tail-calibration → revert (construction defect).

**Remaining work, ranked:**
1. **Rebase onto latest origin/main + green CI** (an env-flaky `test_embedding_similarity` transformers-download test is pre-existing/unrelated) + adversarial diff review → merge → **deploy observe-only** (starts the soak clock; every day deferred is N lost).
2. **Post-deploy real-data verify** (the mechanism check that needs the live model): the daemon's recorded crypto partition now telescopes + stamps xgb_pava, and the ETH `less` tail calibrates to ~0 on the REAL model (not the stub).
3. **P1b — full canonical ladder recording** (record untraded far brackets as `tradable=false` scoring-only, same `band_probabilities` path). Panel: HIGH-priority-before-Aug-19 for coverage — un-drops gapped/UNDER events IF far-tail scores are earned (not clamped); gate must emit the tail sub-score.
4. **Settlement 0-YES follow-up:** the daemon logs many "0 YES across N brackets — skipping" events (the settling price maps to no recorded bracket, or a tail-settlement/mapping bug — likely the string-fallback `B`→`less` mislabel, P2). Investigate — it loses coverage.
5. **P2 — `dist_model` (native quantile-CDF) as a PARALLEL record-only scored identity.** After Aug-19 (or before as a second side-channel with a FAMILY-WISE multiple-testing correction pre-registered — do NOT silently add + cherry-pick the winner). The architecturally-right distributional model; P1a proves the gate mechanics + a directional-derived candidate.

**Traps to hold (panel):** model/code freeze; tail-calibration ≠ RPS; single-reader invariant on the scored partition; bracket-index alignment (scored grid == settle grid); micro-clamp→renormalize ordering; report N_attempted/N_scored/N_dropped split; pre-register the extension rule + any P1b/P2 protocol amendment before a data look.
