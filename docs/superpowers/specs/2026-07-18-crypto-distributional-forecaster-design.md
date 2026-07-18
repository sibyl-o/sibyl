# Crypto event-level distributional forecaster (candidate_4 MVP)

**Date:** 2026-07-18
**Status:** Design — pending user review
**Author:** operator + Claude
**Related:** `docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md` (the triage that produced the `candidate_4` verdict); `project_v17_triage_result_2026-07-17` (memory); ADR-021 (measurement-first, $0-by-construction); `.claude/rules/kalshi-betting.md` §Crypto scalar-bracket markets.

## Purpose

The v17 crypto DL cohort forecasts **per-strike** `P(price > K)` for scalar-bracket event ladders (e.g. "BTC price at 1pm" — a mutually-exclusive partition of one `less` bottom tail + many `between` brackets + one `greater` top tail; exactly one settles YES, so bracket probabilities sum to 1). A live serve-faithful triage (2026-07-17) found all 5 models **strike-blind** — they cannot rank strike monotonically — with verdict **`candidate_4` (rearchitect)**: 0 retrain-viable, 3 structurally-flat, mamba a dead head. Root cause: trained per-strike on ±5% strikes via cross-sectional interleaved windows, which taught the nets to ignore strike; served at far-tail strikes (13–45% out) OOD. A serve-parity *retrain* cannot fix an architecture whose per-strike framing is the defect.

This spec designs the replacement: an **event-level distributional forecaster**. Predict the forward-return distribution **once per event** from a feature sequence, then derive every bracket probability coherently from that distribution. Strike-awareness and partition-coherence become **structural properties of a CDF**, not something the network must learn — which the per-strike design could never guarantee.

The design was hardened by a 6-model expert panel (2026-07-18). The panel's two load-bearing corrections: (a) the distributional head must be **heavy-tailed** (Student-t), not a Gaussian mixture — Gaussian tails decay far too fast for the 13–45% brackets at short horizons where crypto returns are jump-driven; (b) a **Phase-0 de-risk gate** must run *before* any neural build, because the loss is dominated by the distribution's body and can look excellent while being useless in the tails we actually trade.

## Scope and non-goals

**In scope (MVP):** a single model that proves the event-level distributional-head approach produces coherent, strike-aware, tail-calibrated bracket probabilities that beat both v17 and an unconditional baseline. Record-only.

**Explicit non-goals (YAGNI):**
- No multi-architecture cohort, no tournament, no registry promotion machinery.
- No live order routing. This is $0-by-construction paper/research substrate (ADR-021); success is *measurement* (calibration + strike-discrimination), not P&L.
- No normalizing flows / mixture heads in the MVP (deferred — see Risks).
- No changes to the existing v17 models, the cohort daemon, or the serve path beyond wiring the new model's `p_above` into the *existing* `band_probabilities`.

## Design overview

For a given anchor time `t` and horizon `h`, the "event" is the asset price at `t + h`. Instead of predicting each bracket independently, the model predicts the distribution of the forward log-return `r = log(price_{t+h} / price_t)`. From that one distribution:

- `p_above(K) = P(price_{t+h} > K) = P(r > log(K / price_t))` — closed-form from the Student-t survival function.
- Feed `p_above` to the **existing** `event_ladder.band_probabilities(markets, p_above)`, which already produces monotone (PAV-enforced) sum-to-1 bracket probabilities for a whole event.

Because all bracket probabilities are derived from a single CDF, strike-monotonicity is mathematical (`1 − CDF(K)` is non-increasing in `K`) and the partition sums to 1 by construction. `band_probabilities`/PAV becomes a **coherence safety check** and a *monitor* (how often it has to reorder — non-zero reordering signals a head bug), not the source of coherence.

The build is small because most of it already exists:
- **Reused:** `event_ladder.band_probabilities` / `event_boundaries` / `pav_non_increasing` (serve-time coherence); `bracket_sequences.generate_sample_points` (anchor sampling); the feature extractor + `load_supplementary_context` (serve-parity features); the strike-discrimination triage tool (`scripts/triage_v17_cohort.py`) for validation.
- **New:** the distributional target (realized forward log-return), the encoder + Student-t head, the training loop, and the serve adapter (Student-t → `p_above`).

## Phase 0 — de-risk gate (build FIRST, cheap, no neural net)

**Rationale (the panel's highest-value point):** NLL/CRPS is dominated by the body of the distribution; the 13–45% tail events are rare and barely move the loss, so a model can be well-calibrated centrally and garbage in the tails we trade. And beating strike-blind v17 on *aggregate* CRPS proves almost nothing. So we must first establish that conditional tail signal exists at all.

**What Phase 0 does:**
1. Fit an **unconditional, volatility-scaled Student-t** baseline to historical 1h log-returns: `r ~ StudentT(loc≈0, scale = c · σ̂_t, df = ν)`, where `σ̂_t` is a cheap realized-vol / EWMA / HAR estimate available at `t`, and `c`, `ν` are fit on history. This is the "no-conditional-skill" reference — it uses only volatility, no learned features.
2. Compute **tail-stratified calibration** on a held-out period: bucket the derived `p_above(K)` at the *actual traded* far-tail strike deciles (13–45% out) and compare predicted probabilities to realized exceedance frequencies (reliability curve + PIT at the tails).
3. Compute the **conditional-signal headroom check:** does a minimal conditional signal (e.g. a couple of vol/momentum features feeding the scale/location via a linear or gradient-boosted mapping) beat the unconditional baseline's **tail-stratified** CRPS with statistical significance?

**Go/no-go gate:** if the minimal conditional model cannot beat the unconditional vol-scaled baseline in the far-tail brackets, the problem is **information-theoretic, not architectural** — no neural head will save it. In that case STOP Phase 1 and report: the actionable levers are widening the horizon or narrowing the traded tail, not rearchitecting the forecaster. Phase 0 is the cheapest possible way to learn this, and it produces the unconditional baseline that Phase 1 is later measured against.

**Phase 0 also outputs the calibration/validation harness** (tail-stratified reliability + PIT + tail-CRPS) reused verbatim in Phase 1.

## Phase 1 — the model (only if Phase 0 shows headroom)

### Target and training data
- **One sample per anchor** (event-level), NOT per-strike. Per-strike sampling is exactly what taught strike-blindness.
- **Target** `y = realized forward log-return = log(close[anchor + horizon_bars] / close[anchor])`. A sibling of `bracket_sequences.build_training_sequences` produces `(X, y)` — it already has `closes[label_idx]`; it currently discards it to make a binary label. Reuse `generate_sample_points` for anchors and the same feature set + serve-parity `context`.
- **Purged / block validation:** overlapping horizons make adjacent samples leak; use purged, embargoed time-block splits (no random shuffling across the horizon window).
- **Train/serve NaN parity:** the ~30 residual-NaN features (long-lookback-at-1h, tick-microstructure) must be masked/imputed identically at train and serve time, or the skew reintroduces spurious signal. The masking policy is fixed once and shared.

### Model
- **Encoder:** a small self-contained temporal encoder (GRU or TCN, ~2 layers) over the feature sequence up to the anchor. Deliberately NOT the v17 trainers (their internals are awkward — the earlier Phase-2 probe hit exactly that); the fix lives in the head, so keep the encoder simple and controllable.
- **Head:** **volatility-scaled Student-t**. The network outputs location `μ`, a raw scale, and raw degrees-of-freedom; the effective scale is `σ = softplus(raw_scale) · σ̂_t` (vol-conditioned — 1h tail mass is driven mostly by the vol regime) and `ν = 2.1 + softplus(raw_ν)` (finite variance, heavy tails). Three interpretable parameters, closed-form CDF, no mode/variance collapse.
- **Assets:** BTC + ETH **pooled**, with asset as a **feature / one-hot** (a full learned embedding is over-engineering at n=2 — it degenerates to a bias). Pooling is justified by the common crypto factor; the vol-scaling `σ̂_t` already lets the two assets carry different scales.
- **Loss:** Student-t **NLL** on the realized forward log-return.

### Serve
`model(sequence) → (μ, σ, ν) → p_above(K) = StudentT_sf((log(K/spot) − μ)/σ; ν) → band_probabilities(markets, p_above) → coherent bracket probs`. Record-only, via the same `ShadowForecaster`/record path the cohort uses; no order path.

## Components (files — new, isolated)

Proposed home: `src/sibyl/domains/crypto/models/distributional/` (a new subpackage; keeps the MVP off the v17 code).

| File | Responsibility |
|---|---|
| `returns_target.py` | Sibling of `build_training_sequences` returning `(X, y=forward log-return, meta)` — event-level, one sample per anchor. Pure/torch-free. |
| `studentt_head.py` | Vol-scaled Student-t parameterization + `nll(y, params, sigma_hat)` (torch, for training) + `p_above(params, sigma_hat, strike, spot)` (survival, for serve). The Student-t CDF needs the regularized incomplete beta `betainc` (not just `erfc`); **resolve during planning** whether `scipy.stats.t`/`scipy.special.betainc` is importable in `src/` (the repo bans scipy in *tests* but `src` availability is unconfirmed) — else use `torch.distributions.StudentT` for the training NLL and a small continued-fraction `betainc` for the torch-free serve path. Pin this before implementation. |
| `encoder.py` | Small GRU/TCN encoder module (the only torch file besides training). |
| `model.py` | `DistributionalForecaster`: encoder + head; `predict(sequence, sigma_hat, spot) -> p_above callable`; loads a checkpoint. |
| `train.py` | Data assembly (`returns_target`) + purged split + NLL loop + checkpoint. Scratch-dir only. |
| `baseline.py` | Phase-0 unconditional vol-scaled Student-t fit + the tail-stratified calibration/CRPS harness (reused by Phase 1 validation). |
| `serve.py` | Wire `model.predict` → `p_above` → `event_ladder.band_probabilities`; the record-only adapter. |

Tests mirror under `tests/unit/domains/crypto/models/distributional/`. Torch-touching tests are marked/skippable (per the triage convention).

## Data flow

```
Phase 0:  history 1h OHLCV ─► forward log-returns ─► fit vol-scaled Student-t (unconditional)
                                                   └► tail-stratified calibration @ traded strikes ──► GO / NO-GO

Phase 1:  features + context ─► encoder ─► (μ, σ=softplus·σ̂_t, ν) ─► NLL(realized fwd return)     [train]
          sequence@t ─► model ─► (μ,σ,ν) ─► p_above(K) ─► band_probabilities(markets) ─► brackets  [serve]
          validation: triage→viable + tail-stratified calibration + tail-CRPS/paired-RPS vs {v17, Phase-0 baseline}
```

## Validation (record-only)

A model passes only if **all** hold on held-out (purged) data:
1. **Strike-discrimination:** re-run `scripts/triage_v17_cohort.py` against the new model → verdict **`viable`** (a distributional head discriminates strike by construction; failing this means a wiring bug).
2. **Tail-stratified calibration:** predicted `p_above(K)` vs. realized exceedance at the traded 13–45% strike deciles (reliability + PIT). Aggregate calibration is NOT sufficient — the tails are the deliverable.
3. **Beats both baselines in the tails:** tail-stratified CRPS / paired RPS vs. **v17** AND the **Phase-0 unconditional vol-scaled baseline**, with statistical significance. Beating v17 alone is a weak bar (v17 is strike-blind); the unconditional baseline is the real one.
4. **Coherence monitor:** `band_probabilities`/PAV reorders `p_above` on <ε of events (non-trivial reordering ⇒ head bug, not just a safety net firing).

## Risks and how they are handled

- **Tail miscalibration / no conditional signal (biggest risk):** the Phase-0 gate is designed precisely to catch this cheaply before the neural build. If Phase 1 trains but tails are miscalibrated, the fallback is isotonic recalibration of the derived `p_above`, then the **quantile + pinball/CRPS head** (the panel's co-recommendation: directly optimizes the scored quantity; needs monotone quantiles + GPD/Hill tail extrapolation) — documented as the Phase-1 fallback, not the MVP default.
- **Student-t unimodality:** a single Student-t cannot represent a bimodal (e.g. binary-catalyst) forward distribution. Accepted for the MVP; a 2-component Student-t mixture is the documented upgrade if diagnostics show bimodality.
- **Small, autocorrelated dataset:** purged/embargoed validation + the parsimonious 3-param head (vs. an over-parameterized mixture) mitigate overfitting.
- **Vol estimate `σ̂_t` availability at serve:** must be computable from the served history alone (EWMA/realized range over the ~230-bar window); no look-ahead. If unavailable, the head falls back to a learned unconditional scale (degrades to a plain Student-t head, still valid).

## Open questions (to resolve during planning, not blockers)

- Horizon(s): the traded events are minutes-to-hours; pick the serve interval/horizon the live crypto ladder actually uses (likely a single primary horizon for the MVP, multi-horizon deferred).
- Exact `σ̂_t` estimator (EWMA vs. realized-range vs. HAR) — decided empirically in Phase 0.
- Whether the encoder is GRU vs. TCN — decided by a quick Phase-1 bake-off; both are cheap.
