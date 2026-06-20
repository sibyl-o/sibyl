# Crypto rolling-recal shadow validation — ADVERSARIAL VERDICT (2026-06-18)

Synthesis of the 3-lens validation of PR #987 (`mem:systems/crypto_rolling_recalibration_shipped`,
`mem:systems/crypto_rolling_recal_gmk_seeded`). I re-ran the load-bearing tests on gmk directly.

## DECISION: do_not_promote (keep shadow/flag-OFF) + FIX THE PERSISTENCE GAP
The draft's RECOMMENDATION is CONFIRMED, but its REASONING ("walk-forward proves all-5 mean-negative
non-stationarity") is WRONG and must be revised. The real reasons not to promote are stronger:

1. NO DISCRIMINATING SIGNAL TO RECALIBRATE. gmk-verified: occupied deciles {0,4,5} (kan widest:
   {0,4,5,6,7,8}); AUC~0.5; 28.5%(tft)/12.6%(others) of rows are a p==0.0 abstain sentinel with
   ~0.21 empirical YES; signal_quantity==0 on ALL rows (pure shadow). Baseline decomposition at the
   event-grouped 70/30 split: simply mapping p==0 → its base rate (sentinel-fix-only) gives Brier
   ~0.181 and BEATS full rolling recal for mamba (0.213) and itransformer (0.194). For tft/kan/wavenet
   rolling beats sentinel-fix only marginally (kan 0.177 vs 0.181, wavenet 0.179 vs 0.181 = noise).
   The "lift" is fixing a degenerate sentinel + regressing a near-constant 0.4-0.5 blob to base rate,
   NOT calibrating a signal. Matches `mem:systems/v17_cohort_no_skill_finding` (Brier-skill negative).

2. ORIGINAL WALK-FORWARD WAS BROKEN (draft's primary evidence is an artifact). gmk-verified event
   clustering: tft 37,885 rows = only 529 events, one event = 54.7% of rows; others ~30.5K rows =
   219 events, one event ~68%. 76% of all post-fix data is in 2 days (06-04/06-05) at base rate ~0.48;
   the other 13 days swing 0.003-0.373. walkfwd_recal.py chunks by equal ROW COUNT → slices the
   mega-batch across train/hold → every fold has settled_at overlap (leakage) + base-rate flips →
   the ±100pp swings and "all negative". An EVENT-GROUPED expanding WF (split on unique settled_at)
   FLIPS to positive: tft +25.4, mamba +9.5, itrans +3.2, kan +5.1, wavenet +6.8 — but negatives
   concentrate in the smallest-train fold-1 (kan -46, wavenet -26, itrans -19), the exact thin-window
   overfit the seed WATCH-POINT flagged.

3. PERSISTENCE GAP (source-confirmed, load-bearing). `single_expert_predictor.py:380` writes
   metadata["rolling_adjusted_prob"]; metadata["calibrated_prob"] only when flag APPLIED (line 384).
   `trading/validator_outcome_ledger.py::_signal_snapshot` (line 124-140) persists model_prob +
   calibrated_prob (only if present) — NEVER rolling_adjusted_prob. So in SHADOW the rolling output is
   dropped at the ledger boundary → 0 rows carry it → forward shadow is UNMEASURABLE from the ledger.
   The backtest is the ONLY evidence, which is why its event-leakage flaw is decisive.

4. GLOBAL ALL-OR-NOTHING FLAG. SIBYL_CRYPTO_ROLLING_RECAL is one env var across the cohort; a
   per-model promote (tft/kan) is NOT representable without new code. Even if you trusted the lift,
   flipping it ON also enables mamba/itransformer where full rolling is WORSE than the trivial
   sentinel fix.

## Adjudicating the 3 lenses
- Lens 1 (methodology): CORRECT on every structural fact (event clustering, degenerate sentinel,
  sign flips on event-grouping, lift is an artifact, persistence gap). Its nuanced "the flip is real
  but the lift isn't genuine" is the right reading.
- Lens 2 (fairness): RIGHT that the 6-chunk WF is broken & a fair WF is positive — but OVER-CLAIMS
  "robust positive lift / per-expert PROMOTE". Its "pooled tft +30%" is dominated by the 06-04/05
  mega-batch (76% of data) and is the same base-rate-learning artifact, not validated forward skill.
- Lens 3 (justification): reached the RIGHT decision (do not promote) via PARTLY-WRONG reasoning
  (accepted the broken WF as genuine non-stationarity; said methodology_sound=true — it isn't).

## Next steps (precondition for EVER revisiting, not for promotion)
1. Fix persistence: write rolling_adjusted_prob (+ rolling_recal_applied) into _signal_snapshot so
   shadow rows carry it. Then measure a true forward shadow.
2. Run forward-only (no overlapping-event) static-vs-rolling Brier/ECE ≥4 weeks spanning a regime
   change; report vs sentinel-fix + base-rate baselines; paired bootstrap CI CLUSTERED BY settled_at
   (independent n is ~200-500, not ~30-38K).
3. The signal problem is upstream (cohort has no skill) — fixing calibration of a non-discriminating
   predictor caps out at the base-rate predictor. Don't chase recal lift until the DL cohort has
   individual skill.
