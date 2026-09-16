# Weather research training integrity

**Goal:** Correct demonstrated preprocessing leakage, shared validation observations,
and artifact reuse without asserting eligibility for compact venue targets.

**Base:** `72be151afd1ee3f54f6a37770fd168936fdf9e1d`.
**Scope:** `weather/trainer.py`, `bias_trainer.py`, one training-contract helper,
focused tests and documentation. No serving, registry, ledger, promotion or live
data changes. Original final-report inputs and issue-pinned forecasts remain absent.

## Evidence and decisions

Baseline trainer suites: 56 passed. New behavioral regressions: 13 failed before
source changes (`/private/tmp/weather-training-red.log`). Twenty API dates fitted
20 bias observations instead of the 16-date training prefix; the newest labels
changed bias. Newest-first rows split one observation's synthetic thresholds across
early stopping and calibration. Held-out rain labels changed saved sigma. Direct
training saved no bias bundle. Existing artifact directories were reused, and NaN
observations silently became binary NO labels.

## Implementation sequence

- [x] Trace both API paths, synthetic labels, sample splitting, and serving manifest.
- [x] Reproduce leakage, overwrite and invalid-label failures before implementation.
- [x] Partition valid input observations by sorted, unique station-local date before
  fitting bias; reserve the newest validation dates and split them by whole date into
  early-stopping and calibration partitions. Refuse fewer than two validation dates.
- [x] Fit fresh bias and precipitation sigma on the training partition only; save the
  exact bias used by the classifier. Keep model-selection metrics explicitly labeled.
- [x] Admit only a fresh/empty output directory; stage the whole bundle and publish
  together. Existing manifests/calibrators/posteriors must never survive a new fit.
- [x] Retain normalized supplied rows and their SHA-256 plus date partitions and
  component hashes in a research receipt. Preserve API observation source and mark
  historical issue time unknown. Never emit `weather_target_basis.json`.
- [ ] Run focused and weather-wide tests, Ruff, mypy and full `just pre-push` with
  the shared Python environment and CommandLineTools OCaml environment.
- [ ] Commit and return exact source SHA, audit findings and check receipts to root
  for independent review. No push, merge, production fitting, promotion or deploy.

The receipt proves which supplied rows and artifact bytes were used; it cannot
prove raw API vintages or final-report target compatibility. Inputs with a claimed
product name alone cannot change that conclusion. Synthetic regression fitting
is test evidence, not trading skill or a production artifact.
