# Independent review: weather research training integrity

Reviewer: `/root/served_identity`, independent of the implementation.
Base: `72be151afd1ee3f54f6a37770fd168936fdf9e1d`.
Reviewed: `f5feace3719659ca623697369d2d61d72159d134`.
Target: `/private/tmp/sibyl-weather-training-20260916` (read-only review).
Date: 2026-09-16.

## Result

No blocking findings in the bounded change.

## Examined behavior

- `train()` validates accepted observation scalars/dates and sorts whole target
  dates before fitting a fresh bias corrector. `_train_bias_from_observations`
  receives only the training prefix and no longer inherits an injected or
  previous fitted bias. The original API path no longer pre-fits all dates.
- Train, early-stopping, and calibration partitions contain disjoint complete
  dates. Masks are applied to the expanded samples by date, including rain/snow,
  so order and strike expansion cannot split a day's examples across partitions.
- Hyperparameter selection, feature pruning/refit, and reported metrics use
  early-stopping data. Calibrators use only the separate calibration dates.
  Metadata/returned results explicitly call the reported metrics uncalibrated
  model-selection scores, without claiming independent holdout skill.
- `_fit_precip_sigma` receives only training observations. The saved bias is the
  same instance used to produce the features. Declared historical forecast issue
  dates are blank; the extractor turns unknown lead into NaN rather than a false
  zero-hour lead.
- Fresh-output guards run before fetching/fitting and again before publication.
  The bundle is written under a sibling temporary directory; failed writes do
  not publish partial files. A concurrently completed nonempty target cannot be
  replaced by the final directory rename. Existing calibration/posterior/target
  manifests cannot be inherited.
- Receipts retain accepted supplied rows and SHA-256s, date partitions and produced
  artifact hashes. Source/vintage validity remains explicitly unverified, and no
  `weather_target_basis.json` is written. The bias-only trainer claims no validation
  metrics. This preserves the prior compact-target gate instead of inventing
  compatibility for observation-extrema training.

## Verification

Independently ran:

```sh
PYTHONPATH=src /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
 tests/unit/domains/weather/test_training_integrity.py \
 tests/unit/domains/weather/test_trainer.py \
 -q -o addopts= --disable-socket --allow-unix-socket
```

Result: **67 passed in 1.46s**. This includes the tiny real classifier save/reload
fixture, actual fitted-input/calibration inspection, future-label perturbation
for bias/precip, invalid-label rejection, failed publication, concurrent bundle
preservation, and research-boundary assertions. No production fitting, external
APIs, registry changes or live DB activity was performed for this review.

## Limits verified as explicit

Receipts prove supplied inputs/result bytes, not original forecast availability
or final-report target semantics. High-temperature bias remains shared with the
low-temperature path. Forecast feature defaults and the existing legacy synthetic
backtest are not repaired or certified by this patch. There is no independent test
set, live forecast skill or authorization to serve compact contracts. These are
documented boundaries, not hidden completion claims.
