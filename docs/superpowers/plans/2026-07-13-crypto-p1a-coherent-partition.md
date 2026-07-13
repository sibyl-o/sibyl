# Crypto P1a — Coherent Scalar-Bracket Partition (Option B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `CryptoPredictionModel.predict_full` emit a **coherent** scalar-bracket partition (per-event bracket P(YES) sum to ~1) derived from the model's OWN P(S>b) signal, isotonic-regularized via the existing `event_ladder.band_probabilities`, so the crypto RPS gate (Σp≈0.01 firewall) admits complete ladders instead of dropping ~98% of them.

**Architecture:** Today `predict_full` scores each bracket leg independently and splits the partition across two distributions — `price_between` → BS lognormal band; tails (`price_above`/`price_below`) → the discriminative XGBoost P(S>K). Two distributions under one event ⇒ Σp≠1. **Option B (panel-unanimous, docs/ panel record 2026-07-13):** evaluate the model's OWN P(S>b) at every event boundary, PAVA-regularize (already done inside `band_probabilities`), read each bracket off the telescoping ladder. Coherent by construction; PAVA preserves the model's (possibly poor) calibration so RPS honestly scores v16b — never substitute a lognormal/SVI density under v16b's identity (that was rejected Option A). Both ledger writers (`directional`/`signal_ensemble` and the in-process `shadow_forecaster`) call this same `predict_full`, so fixing it fixes both, each under its own identity.

**Tech Stack:** Python; `src/sibyl/domains/crypto/{model.py, event_ladder.py, bracket_scan.py}`; existing `band_probabilities`/PAVA; XGBoost predict path.

## Global Constraints

- **Fail-soft, never block the trade path.** Any failure to assemble the event or build `p_above` falls back to the CURRENT per-contract behaviour (the event then stays incoherent and is dropped by the firewall — honestly INSUFFICIENT). No exception escapes `predict_full`.
- **One `(spot, vol, tte)` snapshot per event.** All boundaries of one event MUST use the identical spot/vol/tte or the ladder stops telescoping. The current `_predict_between` per-contract vol pick is the anti-pattern to avoid.
- **Honest provenance.** Every coherently-scored bracket result carries `band_prob_method="xgb_pava"` (vs the legacy `"crypto_band"`/ML method), so the paired comparison and scoreboard can see the partition was model-signal + isotonic-projected, not a substituted density.
- **Scope split.** P1a fixes events with a COMPLETE bounded ladder (the ~154 OVER events, Σp≈2.1 → ~1). Events missing a tail (the ~112 UNDER events, Σp≈0.18) telescope to <1 and stay dropped — that is **P1b** (recording completeness), out of scope here.
- **Observe/paper only** ($0 live, ADR-021 honest-or-empty). Coherent ≠ calibrated: the firewall admits ANY telescoping partition, so the acceptance test is RPS on settled events + Σp, not Σp alone.
- **No new registry version.** This changes how `crypto_v16b`'s partition is DERIVED, under the same model_id/version; the RPS series continues under the existing identity (provenance stamp distinguishes method).

---

## File Structure

- Modify `src/sibyl/domains/crypto/model.py` — add `_p_above_provider(...)`, `_coherent_partition_for_event(...)`, an event-cache field, and the event-aware branch + snapshot in `predict_full`; drop the recorded-prob clamp.
- Reuse (no change) `src/sibyl/domains/crypto/event_ladder.py::band_probabilities` / `pav_non_increasing` / `LadderResult`.
- Reuse `src/sibyl/domains/crypto/bracket_scan.py` — read the scanned event's full ladder (all tails + betweens, pre trade-cap) via `_SCANNED_MARKETS` / a small accessor.
- Tests: `tests/unit/domains/crypto/test_coherent_partition.py` (new).

---

### Task 1: Strike-parameterizable `p_above(b)` from the model's own signal

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (new method `_p_above_provider`)
- Test: `tests/unit/domains/crypto/test_coherent_partition.py`

**Interfaces:**
- Produces: `_p_above_provider(self, *, asset, spot, vol, tte, context) -> Callable[[float], float]` — returns `p_above(b) = P(S > b)` in `[1e-4, 1-1e-4]`, evaluating the model's OWN discriminative P(S>K) at strike `b`. Non-monotone output is allowed (PAVA corrects it downstream). Memoizes per `b` within the returned closure.

**Mechanism (the crux):** for a boundary `b`, build a synthetic `price_above` `ContractMetadata` at strike `b` for `asset` and call the model's raw P(S>K) computation — the value `_predict_ml` produces BEFORE the `price_below` inversion and the `[0.01,0.99]` clamp. Extract that raw path into a helper `_raw_p_above(strike, asset, spot, vol, tte, context) -> float | None` so both the tail path and the provider share it (no logic fork). Return `None` on any failure; the provider then raises a sentinel that the caller (Task 3) catches to fall back.

- [ ] **Step 1: Write the failing test** — a monotone source telescopes, a non-monotone source is PAVA-fixed and still telescopes.

```python
def test_p_above_provider_telescopes_via_band_probabilities():
    from sibyl.domains.crypto.event_ladder import band_probabilities
    model = _loaded_stub_model()  # xgb stub returning a fixed P(S>K) shape by strike
    p_above = model._p_above_provider(asset="BTC", spot=60000, vol=0.6, tte=0.02, context={})
    markets = _full_ladder_markets("KXBTC-26JUL0323")  # less + 6 between + greater
    res = band_probabilities(markets, p_above)
    assert abs(res.prob_sum - 1.0) <= 0.01           # telescopes
    assert all(0.0 <= p <= 1.0 for p in res.probabilities.values())
```

- [ ] **Step 2: Run it — FAIL** (`_p_above_provider` undefined).
- [ ] **Step 3: Implement `_raw_p_above` (extract from `_predict_ml`) + `_p_above_provider`.** The provider closes over one `(spot, vol, tte)` snapshot; `p_above(b)` builds the synthetic strike-`b` metadata, calls `_raw_p_above`, clamps to `[1e-4, 1-1e-4]`, memoizes in a local dict.
- [ ] **Step 4: Run tests — PASS.**
- [ ] **Step 5: Commit** `feat(crypto): strike-parameterizable p_above from the model's own P(S>b)`.

**RISK (call out in the PR):** re-running feature extraction per boundary (~10/event) may be slow; memoize per event+snapshot and, if profiling shows it, split strike-independent features (extract once) from strike-dependent (moneyness) in a follow-up — NOT in this task.

---

### Task 2: Assemble the full scored ladder for an event

**Files:**
- Modify: `src/sibyl/domains/crypto/bracket_scan.py` (add `scanned_event_markets(event_ticker) -> list[dict]`)
- Test: `tests/unit/domains/crypto/test_coherent_partition.py`

**Interfaces:**
- Produces: `scanned_event_markets(event_ticker: str) -> list[dict]` — all scanned market dicts (strike_type/floor_strike/cap_strike/ticker/event_ticker) for the event, **before** the `select_event_ladder` trade-cap, so the ladder is the complete bounded partition (one `less`, all `between`, one `greater`). Empty list ⇒ event not scanned ⇒ caller falls back.

- [ ] **Step 1: Write the failing test** — assembling a scanned event returns the full bounded ladder (tails present), and a contiguous boundary set.
- [ ] **Step 2: Run — FAIL.**
- [ ] **Step 3: Implement** — `[m for m in _SCANNED_MARKETS.values() if scalar_bracket_event_id(m["ticker"]) == event_ticker]` (reuse `scalar_bracket_event_id` from `exchanges/kalshi/dedup.py`), filtered to `strike_type in {greater,less,between}`.
- [ ] **Step 4: Run — PASS.**
- [ ] **Step 5: Commit** `feat(crypto): scanned_event_markets accessor for full-ladder scoring`.

---

### Task 3: Event-aware `predict_full` with one snapshot + memoized ladder

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (`predict_full` branch + `_coherent_partition_for_event`; add `self._ladder_cache`)
- Test: `tests/unit/domains/crypto/test_coherent_partition.py`

**Interfaces:**
- Consumes: Task 1 `_p_above_provider`, Task 2 `scanned_event_markets`, `band_probabilities`.
- Produces: `_coherent_partition_for_event(self, event_ticker, asset, spot, vol, tte, context) -> dict[str, float] | None` — `{ticker: coherent P(YES)}` over the full ladder, or `None` (fall back). Memoized on `self._ladder_cache` keyed `(event_ticker, round(spot), round(tte, 6))` so every sibling leg in one scan cycle reads the IDENTICAL partition.

- [ ] **Step 1: Write the failing test** — `predict_full` on any bracket leg of a scanned event returns the leg's coherent prob; summing all legs' probs of the event ≈ 1; a `price_below`/`less` deep-ITM tail returns ~0.99, the far `greater` tail ~0.01 (calibrated by the coherent ladder, not the 0.846 garbage).

```python
def test_predict_full_bracket_leg_is_coherent_and_tails_calibrated():
    model = _loaded_stub_model(); _register_scanned_event(model, "KXBTC-26JUL0323", spot=62450)
    probs = {t: model.predict_full(t, _meta(t), spot_price=62450)["probability"]
             for t in _event_tickers("KXBTC-26JUL0323")}
    assert abs(sum(probs.values()) - 1.0) <= 0.01
    assert probs["KXBTC-26JUL0323-T50700"] < 0.02        # deep-OTM less tail ~0
```

- [ ] **Step 2: Run — FAIL.**
- [ ] **Step 3: Implement.** In `predict_full`, after the spot sync, BEFORE the `price_between` early-return: if `metadata.contract_type in {price_between, price_above, price_below}` AND `scanned_event_markets(event_ticker)` is non-empty (≥2), pick ONE snapshot (`spot=self._spot_prices[asset]`, `vol=` ATM/event vol via the SAME priority `_predict_between` uses but resolved ONCE per event, `tte=_time_to_expiry(metadata)`), call `_coherent_partition_for_event`, and if it returns a dict containing this contract's ticker, return `{probability: probs[ticker], confidence: <from n_violations>, model_type: "crypto_coherent_ladder", band_prob_method: "xgb_pava", should_trade: ...}`. On `None` or missing ticker, fall through to the existing per-contract code (unchanged).
- [ ] **Step 4: Run — PASS** (+ the full monitoring/crypto suites unaffected).
- [ ] **Step 5: Commit** `feat(crypto): event-aware coherent partition in predict_full (Option B)`.

**RISK:** vol MUST be resolved once per event; assert in the test that two legs of one event that individually would pick different vols still get the same partition (snapshot-consistent).

---

### Task 4: Honest provenance stamp onto the ledger

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (result dict) + verify `execution/crypto_bracket_fields.py` / the record path forwards `band_prob_method` into `Signal.metadata`.
- Test: `tests/unit/domains/crypto/test_coherent_partition.py` + a record-path assertion.

- [ ] **Step 1: Write the failing test** — a coherently-scored contract's result carries `band_prob_method="xgb_pava"`; a non-scanned (fallback) contract does NOT.
- [ ] **Step 2: Run — FAIL.**
- [ ] **Step 3: Implement** — stamp `band_prob_method` in the Task-3 result; confirm it reaches the alpha-ledger row (metadata passthrough; add the field to the forwarded keys if dropped).
- [ ] **Step 4: Run — PASS.**
- [ ] **Step 5: Commit** `feat(crypto): stamp band_prob_method=xgb_pava provenance`.

---

### Task 5: Drop the per-bracket clamp on the RECORDED probability

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (the coherent-ladder result path; keep the trade-safe `[0.01,0.99]` clamp ONLY at Kelly/sizing point-of-use, not on the recorded forecast_prob)
- Test: `tests/unit/domains/crypto/test_coherent_partition.py`

**Interfaces:**
- Consumes: Task 3 result.

- [ ] **Step 1: Write the failing test** — a coherent partition with a genuine far-OTM bracket at 0.003 records 0.003 (NOT floored to 0.01), and the event still telescopes to ~1 (the clamp was the second Σp-inflation source).
- [ ] **Step 2: Run — FAIL** (current code floors to 0.01).
- [ ] **Step 3: Implement** — the coherent-ladder path returns the unclamped `band_probabilities` value (already `[1e-4, 1-1e-4]` bounded inside `event_ladder`); ensure no downstream `max(0.01, min(0.99, ...))` re-floors the RECORDED prob. Sizing/Kelly consumers keep their own clamp.
- [ ] **Step 4: Run — PASS.**
- [ ] **Step 5: Commit** `fix(crypto): don't floor recorded far-OTM bracket probs (Σp inflation)`.

---

### Task 6: Coverage + acceptance verification (live-DB, not just unit)

**Files:**
- Add: `scripts/verify_crypto_partition_coverage.py` (one-shot: recompute recent settled events through the new path, report Σp-pass-rate + RPS).

- [ ] **Step 1:** script recomputes the last-N settled crypto events' partitions through the new `predict_full`, reports (a) fraction with |Σp−1|≤0.01 (target: the ~154 complete-ladder events now pass, up from ~11), (b) mean RPS on those settled events (the SEMANTIC check — a coherent-but-garbage partition would show here), (c) tail calibration on a spot-check event (the ETH 0.846 tail → ~0).
- [ ] **Step 2:** run on gmk read-replica; PASTE the numbers into the PR. If RPS is not materially better than the `1/M` baseline, STOP — coherence without skill means P1a delivered a valid-but-useless partition and the gate should stay INSUFFICIENT pending dist_model (P2), not be populated with noise.
- [ ] **Step 3: Commit** `chore(crypto): partition coverage+RPS verification script`.

---

## Sequencing / ship decision (per panel)

Ship P1a only if Task 6 shows (a) the complete-ladder events now pass the firewall AND (b) RPS beats the `1/M` baseline on settled events. If RPS is at/worse-than baseline, the honest outcome is: keep crypto INSUFFICIENT at the first look and pursue **P2** (score the native distributional `dist_model` as a parallel identity) — do NOT populate the gate with coherent noise. P1b (record both tails for the UNDER events) is a separate follow-up regardless.

## Self-Review notes
- Every task fails-soft to the current path (Global Constraint 1) — no task can break live crypto paper trading.
- The p_above source is the model's own signal (Option B), never lognormal/SVI-under-v16b (rejected Option A) — Task 1 uses `_raw_p_above`, not `lognormal_p_above`.
- Snapshot consistency is enforced in Task 3 and tested; the clamp-drop is isolated in Task 5 so its Σp effect is measurable.
- Task 6 is the honesty gate: coherence is necessary-not-sufficient; RPS on settled events is the real acceptance test.
