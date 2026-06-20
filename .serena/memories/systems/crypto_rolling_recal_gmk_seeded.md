# Crypto rolling recal — SEEDED on gmk (2026-06-18, shadow/flag-OFF)

Deploy + seed of PR #987 (`mem:systems/crypto_rolling_recalibration_shipped`). Done:
1. gmk pulled main → HEAD 46e6496f (post-merge hook auto-restarted daemons).
2. `scripts/refit_rolling_calibrators.py --window-days 16` (post-2026-06-02 only, avoids the
   pre-fix bracket-mis-spec pollution) → wrote all 5 sidecars
   `models/crypto_<arch>_v17/<arch>/rolling_calibrator.json` (~30–38K rows each).
   Tracker ECE on the build window: tft 0.093, mamba **0.261** (most miscalibrated — matches the
   mean-0.07-vs-0.46 finding), itransformer 0.073, kan 0.139, wavenet 0.070.
3. Restarted `sibyl-paper-crypto-v17-cohort.service` (user scope) so predictors load the sidecars.
4. Confirmed `SIBYL_CRYPTO_ROLLING_RECAL` is NOT in /etc/sibyl/env → default OFF (shadow): emitted
   probs unchanged, `rolling_adjusted_prob` recorded in metadata only.

Shadow `rolling_adjusted_prob` accrues in validator_decisions/outcomes on each scan cycle going forward.

## WATCH-POINT (honest caveat for validation)
The sidecars produce CONCENTRATED, sometimes EXTREME corrections (e.g. tft adj(0.5)→0.003), because
each expert predicts in a narrow band → only a few buckets are populated (others correctly return raw
= fail-closed). This could be a real fix OR in-sample overfit to the 16-day window. The forward shadow
comparison is exactly the safeguard — do NOT promote (flip the flag) on the build-window ECE; require a
FORWARD Brier/ECE lift of rolling_adjusted_prob vs static signal_predicted_prob on settled outcomes,
kan first (AUC ~0.70). Promotion is loop-safe already (calibrated_prob persisted + preferred).

## To validate later (operator)
Read forward validator_outcomes for the 5 model_ids; per model compute Brier/ECE of
`rolling_adjusted_prob` vs `signal_predicted_prob` against `actual_outcome_yes`. If rolling clearly
wins forward → set `SIBYL_CRYPTO_ROLLING_RECAL=1` in /etc/sibyl/env + restart the daemon. If extreme
corrections hurt forward Brier → re-refit with a longer window or a higher per-bucket min_observations
(the from_observations knob the review flagged as not-yet-exposed in the refit script).

## Re-refit cadence
Manual for now (no timer). Re-run the refit script periodically to track drift; a systemd timer is the
documented deploy follow-up.