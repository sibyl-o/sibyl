# Crypto rolling recalibration — SHIPPED (2026-06-18, PR #987, main 46e6496f)

The fix for the calibration half of the crypto train-vs-live gap
(`mem:systems/crypto_train_vs_live_skill_gap`). All 11 CI checks green; merged.

## What shipped (default-OFF / shadow)
- `BayesianCalibrationTracker.from_observations` (learning/calibration.py) — windowed-rebuild primitive.
- `domains/crypto/rolling_calibration.py::build_rolling_calibrator` — per-model recalibrator from the
  recent `validator_outcomes` window; fail-soft (None on insufficient/unreadable); writes
  `<model_dir>/rolling_calibrator.json`. MIN_ROWS=200, window-rebuild (drops stale pre-fix era).
- `SingleExpertPredictor` (domains/crypto/single_expert_predictor.py) — loads the sidecar, applies it
  AFTER the static BetaCalibrator. **DEFAULT-OFF**: records `rolling_adjusted_prob` in metadata
  (shadow) but emits the static prob unless `SIBYL_CRYPTO_ROLLING_RECAL` is truthy. Fail-closed:
  missing/corrupt sidecar or sparse bucket → no-op.
- `scripts/refit_rolling_calibrators.py` — operator-run cohort sidecar rebuild (no timer yet — deploy follow-up).

## Loop-safety is MECHANICAL (not just documented)
`validator_outcome_ledger._signal_snapshot` persists `calibrated_prob` (the pre-rolling static prob)
when the rolling layer is applied; `build_rolling_calibrator` PREFERS `calibrated_prob` over the
emitted `signal_predicted_prob`. So the refit always buckets the static prob in BOTH shadow and
promoted modes → no recalibrate-the-recalibrated loop. (Closed a review Critical.)

## Operator validation path (gmk — NOT yet done)
1. Deploy: gmk `git pull` + RESTART the cohort_shadow daemon (persistent daemons import sibyl once —
   stale code otherwise; see post-merge hook / restart_stale_daemons).
2. Run `scripts/refit_rolling_calibrators.py --window-days 30` to build the 5 sidecars from the ledger.
3. Let shadow `rolling_adjusted_prob` accrue on a FORWARD window of settled outcomes.
4. Compare `rolling_adjusted_prob` vs static `signal_predicted_prob` on settled outcomes (Brier/ECE),
   kan first (post-fix holdout AUC ~0.70 — best candidate).
5. ONLY if the forward lift validates: set `SIBYL_CRYPTO_ROLLING_RECAL=1` (loop-safety already in place).

## Scope / honesty
This fixes CALIBRATION, not signal. Even validated, the cohort's ranking is weak (AUC ~0.55–0.70) and
0.98-correlated → the decorrelation effort stays correctly STOPPED
(`mem:systems/v17_cohort_no_skill_finding`), and v1.4 DirichletStacker stays moot. The §5 gate
(`mem:systems/adr005_section5_honest_diversity_gate`) holds correctly.

Plan: `docs/superpowers/plans/2026-06-18-crypto-rolling-recalibration.md`.