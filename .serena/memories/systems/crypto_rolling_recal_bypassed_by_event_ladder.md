# Crypto rolling recal — was bypassed by event-ladder; FIXED + verified live (2026-06-18)

## RESOLVED (PR #990, main 4220d57a)
The rolling recal now runs on the LIVE event-ladder path and is verified emitting on gmk.

### The bug (discovered during #989 deployment verification)
The #987 rolling layer lived in `SingleExpertPredictor.predict()`, but the live crypto cohort records
event-ladder BAND probabilities via `cohort_shadow.record_known_prediction` (daemon `cycle()` =
"event-ladder for real brackets, per-contract for synthetic"). The ladder calls `predict()` only for
`P(S>boundary)`, DISCARDS its metadata, composes per-bracket band probs, and records those. So
`rolling_adjusted_prob` was computed-then-discarded; never reached the ledger; forward shadow
unmeasurable. Also a semantic mismatch: recal'd raw P(YES) but recorded/scored band probs.

### The fix (#990)
- REVERTED the rolling block from `predict()` (+ its local flag helper). Predictor still loads its
  sidecar, exposed via `rolling_tracker` property.
- ADDED `CohortShadowRunner._apply_rolling`, applied at the RECORDING boundary in
  `record_known_prediction` (the live band-prob path): default-off/shadow records `rolling_adjusted_prob`
  without changing the emitted band prob; flag-on emits recalibrated band prob + records `calibrated_prob`
  (pre-rolling) for loop-safe refit. Recalibrates the SAME quantity `build_rolling_calibrator` learns
  from (the recorded band prob) → loop-safety + #989 persistence carry over; semantic mismatch fixed.
- NOT applied on `record_contract` (synthetic/per-contract): raw P(YES) is a different distribution the
  band-prob calibrator never saw, and synthetic contracts never settle to train it (adversarial review
  caught this; removed recal there).
- Tests exercise the LIVE `record_known_prediction` path — the regression guard against "works in a
  predict() test, inert live" (the trap that bit #987/#989).

### Verified LIVE on gmk (after deploy + restart sibyl-paper-crypto-v17-cohort.service)
Last 50 `validator_decisions` rows: `rolling_adjusted_prob` present on ALL 5 models;
`rolling_recal_applied=False` (shadow); daemon `events=1` (event-ladder active). The field that failed
to appear across the whole thread now appears on the live path. Once these settle, the poller's
`_build_row` (#989) copies the field into `validator_outcomes` → forward shadow is genuinely measurable.

## Scope honesty (unchanged)
This makes the recal correctly-placed + forward-measurable. It does NOT create signal — the cohort still
has AUC~0.5 / no edge (`mem:systems/v17_cohort_no_skill_finding`,
`mem:systems/crypto_rolling_recal_validated_no_genuine_lift`). SIBYL_CRYPTO_ROLLING_RECAL stays OFF;
flip only after a forward shadow lift validates (it likely won't for this cohort).

## Lesson (the big one)
Verify a feature on the ACTUAL live code path, not unit tests + isolated reproductions. predict() vs the
event-ladder `record_known_prediction` are different paths; anything added to predict() is inert for real
brackets. Took /proc + zombie + import-resolution + epoch-mtime forensics, then reading daemon.cycle(),
to find it — then a deploy + live-ledger check to CONFIRM the fix (not just assume).