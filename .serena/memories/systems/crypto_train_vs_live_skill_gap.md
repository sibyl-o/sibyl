# Crypto train-vs-live skill gap — DIAGNOSED (2026-06-18)

Investigation of why crypto models' training metrics don't translate to live skill.
Supersedes the cruder first pass (and the over-claims in PR #974, see Corrections).

## What the data actually shows (gmk validator_outcomes, sliced at the 2026-06-02 bracket-spec fix)
- **Pre-fix data is POLLUTED** (scalar-bracket spec wrong until 2026-06-02): base rate 0.24,
  Brier-skill −0.16…−0.43. This dominated the initial "no skill" headline → exclude it.
- **Post-fix, 4/5 DL experts are break-even** (Brier-skill ≈ −0.02…+0.01) with **weak-to-moderate
  RANKING** (full post-fix AUC 0.54–0.59). Base rate jumped to ~0.46 at the fix.
- **Recalibration test** (post-fix, temporal 70/30, Platt on train → holdout): holdout AUC
  0.53–0.70 (**kan 0.699**, itransformer 0.609, wavenet 0.608, mamba 0.592, tft 0.528).
  Recal recovers most negative Brier-skill toward 0 (tft −0.261→−0.036; kan −0.183→−0.084)
  but NOT clearly positive — a static recal can't track live base-rate non-stationarity.

## Root cause (the diagnosis)
The gap is NOT "no signal" and NOT a DL-architecture problem. It is:
1. **Historical bracket-mis-spec pollution** (pre-2026-06-02) dragging skill very negative.
2. **Static train-time calibration + base-rate non-stationarity.** `single_expert_predictor.py:326`
   applies a `BetaCalibrator` loaded from a train-time sidecar (`beta_calibrator.json`) — there is
   **NO rolling/online recalibration.** Calibrated to the ~0.24 training base rate, never adapts to
   the live ~0.46. So a weak-but-real ranking signal (AUC up to 0.70) is buried under miscalibration.

## Recommended fix (concrete, bounded, generalizes)
**Rolling/online recalibration** that periodically refits the calibrator on recent settled outcomes
(validator_outcomes already has the data). Likely lifts the cohort from break-even to weakly-positive
Brier-skill, and helps ANY domain with a shifting live base rate — not just crypto. kan is the
standout ranker (AUC 0.70 recent) and the best single candidate to validate the fix on.

## Decorrelation verdict UNCHANGED
The cohort is still 0.98-correlated with weak individual signal; kan likely carries most of it and the
others are correlated near-duplicates. Decorrelation still won't manufacture independent alpha. The
§5 gate `mem:systems/adr005_section5_honest_diversity_gate` holds correctly.

## Corrections to PR #974 / earlier memory (I over-claimed)
- "Nothing has skill" was too harsh — that was dominated by PRE-FIX polluted data. Post-fix there is
  weak ranking (AUC up to 0.70).
- "XGBoost base also no-skill on the SAME task" — NOT same task: crypto_v16b is scored on a different
  contract subset (base 0.18, n=542) than the DL cohort (base 0.46, n=30K). Drop that comparison.

## Caveats
Holdout n~9–11K (decent) but post-fix history is short; non-stationarity is real (recent kan AUC 0.70 >
older 0.54 — could be regime or small-sample). Confirm the rolling-recal lift on a forward holdout
before trusting it.