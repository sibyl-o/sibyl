# Crypto rolling recal — VALIDATED: no genuine shadow lift (2026-06-18)

Validation of PR #987 on gmk (`mem:systems/crypto_rolling_recal_gmk_seeded`), with adversarial
verification (3-lens workflow). Outcome: **do NOT promote** — confirmed, but my first-pass reasoning
was WRONG and had a real methodology bug.

## The bug I made (caught by adversarial verify)
My walk-forward chunked the ledger by equal ROW COUNT. But crypto scalar-bracket markets have MANY legs
per settled event (the `.claude/rules/kalshi-betting.md` partition): the ~30–38K rows/model are only
~200–529 distinct `settled_at` EVENTS — ONE event = 55–68% of rows; 76% of post-fix data is in 2 days.
Row-count chunking SPLITS a single mega-event across the train/hold boundary → event-level LEAKAGE +
per-event base-rate domination. The "±100pp per-fold variance / all-5-mean-negative" I reported was a
CHUNKING ARTIFACT, not non-stationarity. **I treated correlated bracket legs as independent rows — the
exact trap the repo's own kalshi rule warns about.** Always group by `settled_at` (one event = one
exposure unit) for any crypto-bracket backtest.

## Corrected result, then the deeper truth
Leak-free (event-grouped, ≥10-day train, daily-aligned) the lift FLIPS to robustly POSITIVE pooled:
tft +29.7%, kan +21%, wavenet +20%, itransformer +12.4%, mamba +2.6% dBrier; 23/25 folds positive.
BUT a baseline decomposition shows that "lift" is a DEGENERATE ARTIFACT, not signal recalibration:
- Predictions are degenerate: occupied deciles {0,4,5}, AUC≈0.5 (no discrimination), 13–29% are a
  `signal_predicted_prob==0.0` ABSTAIN sentinel (≈21% empirical YES), rest cluster ~0.47–0.50,
  `signal_quantity==0` on every row (all shadow, none traded).
- Simply mapping the p==0 sentinel → its base rate (everything else untouched) gives Brier ≈0.181 for
  4/5 models — BETTER than full rolling recal; for mamba/itransformer full rolling is WORSE than the
  trivial sentinel fix; kan/wavenet within noise. So the gain = "fix an abstain sentinel + regress a
  near-constant 0.49 blob to base rate", NOT recalibrating a discriminating signal (there is none).

## Decision (3 independent grounds) → DO NOT flip SIBYL_CRYPTO_ROLLING_RECAL
(a) No discriminating signal to recalibrate (AUC~0.5; trivial baselines match/beat the recal).
(b) Global flag is all-or-nothing; full rolling is WORSE than baselines for some models.
(c) Persistence gap: `rolling_adjusted_prob` is set in prediction metadata (single_expert_predictor.py:380)
    but `_signal_snapshot` (validator_outcome_ledger.py) never persists it → live forward shadow is
    UNMEASURABLE from the ledger. The backtest is the only evidence, and corrected it shows no real signal.

## Recommended (NOT done — would be building on a no-signal cohort)
- Persistence fix: add `rolling_adjusted_prob`/`rolling_recal_applied` to `_signal_snapshot` (mirrors the
  `calibrated_prob` capture) — a real #987 defect; only worth it IF pursuing forward shadow.
- Any real backtest must be EVENT-GROUPED + decomposed vs sentinel-fix & base-rate baselines + event-
  clustered CIs (leg-level n is ~60–140x inflated).
- The REAL fix is upstream: the v17 DL cohort has no signal (AUC~0.5 — `mem:systems/v17_cohort_no_skill_finding`).
  Calibration cannot manufacture alpha. Stop building on this cohort; a DL cohort with genuine signal is
  the prerequisite for v1.4 (DirichletStacker).

## Process win
The adversarial workflow caught my event-leakage bug, corrected it, AND blocked the over-correction
("it works!") by exposing the sentinel/base-rate artifact. Net recommendation unchanged (don't promote),
but now for sound reasons.