# Weather research training integrity

Date: 2026-09-16. Base: `72be151afd1ee3f54f6a37770fd168936fdf9e1d`
(weather contract semantics draft). Branch: `codex/weather-training-integrity-2026-09-16`.

## Result

Weather research training now separates learned preprocessing, model selection
and calibration by whole chronological dates, saves the exact fitted bias used
by its features, and refuses to reuse existing artifact directories. Both trainers
publish a staged complete bundle with supplied input rows, hashes and an explicit
research receipt. Nonfinite labels are rejected before classifier fitting.

**This does not make an artifact eligible for compact venue targets.** No final
report corpus or original forecast issue archive was provided. The existing API
paths supply NWS/METAR extrema and unpinned historical forecast aggregates. They
cannot produce the prior draft's `weather_target_basis.json`. No production model
was fitted, relabeled, promoted or deployed; all fitting here used temporary
synthetic regression fixtures. No live DB operation or registry write ran.

## Confirmed failures and fixes

| Boundary | Reproduction before correction | Correction |
|---|---|---|
| API inputs → learned bias | Twenty observations fitted twenty bias residuals before an 80/20 date split; changing only the newest four labels changed the features of the training prefix. | Split valid observations first, then fit a fresh bias on the sixteen training dates. Injected bias with unknown fit dates is refused. Direct and API paths use the same implementation. |
| Expanded samples → calibration | Newest-first API ordering assigned forecast marker 77 to both early stopping and calibration; early stopping also contained newer days than calibration. Synthetic thresholds from one observation crossed the boundary. | Assign whole dates to training, then the older 60% of validation dates to early stopping and the newer 40% to calibration. Require at least two distinct validation dates. Input ordering no longer defines these partitions. |
| Labels → precipitation spread | Altering only held-out rain labels changed saved `rain_sigma_ln`. | Rain and snow spread fits receive only the same training prefix. |
| Direct fitting → artifact bundle | `train()` computed features with an in-memory bias but omitted `bias_corrections.json`; API fitting wrote bias before classifier fitting could succeed. | Defer all writes until fitting/calibration finish, then save the exact feature bias in the same staged bundle. |
| New fit → existing output | A pre-existing compatibility manifest, calibrator or Bayesian posterior survived new training. Existing serving hashes normally reject changed attested components; no compact-admission bypass was established. | Reject nonempty output directories before fetch/fitting and again at publication. Stage complete files in a sibling temporary directory; write failure cannot publish a partial bundle. An existing completed concurrent bundle cannot be replaced. |
| Observation scalar → binary label | NaN and negative infinity became NO, positive infinity became YES. | Require finite numeric temperature inputs and optional precipitation/snow labels before comparison. |
| Historical source → receipt | API merges discarded `ObservationData.source` and treated `forecast_date=target_date` as a forecast issue date. | Preserve the reported observation channel and forecast location basis; set historical issue date to unknown instead of constructing zero-hour lead features. |

## What the receipt proves

`training_observations.json` retains the complete accepted, sorted supplied rows.
`training_receipt.json` records their SHA-256, count, observation source channels,
date partitions and all produced file hashes. A bias-only receipt records fit
dates and no validation metrics. Classifier `metadata.json`, returned results and
the receipt identify research-only scope and model-selection metric role. None
claims verified final-report labels, original forecast issue time, or compact
target eligibility. Arbitrary caller-supplied product/source strings cannot grant
eligibility; the helper never emits a serving compatibility manifest.

These are hashes of supplied, normalized rows, not raw API response archives or
evidence that a source was available at a historical decision. The existing
high-temperature bias is still shared with the low-temperature path, sparse
forecast features still have their existing defaults, and synthetic threshold
metrics are not evidence for the venue's rounded final-report event. Reported
accuracy/AUC/Brier evaluate the uncalibrated model on its early-stopping/model-
selection partition; there is no independent test set or skill claim.

`backtest.py` was traced and remains a legacy synthetic-threshold simulation using
caller-supplied observation dictionaries and an assumed market price. This patch
does not certify its labels, vintages, independent evaluation or PnL as tradable
venue evidence. No loader in these paths supplies the missing immutable corpus.

## Tests and review checkpoint

- Baseline existing trainer tests: **56 passed**.
- New failure run before source changes: **13 failed**; retained log
  `/private/tmp/weather-training-red.log`.
- Full weather-domain suite after the bounded correction: **932 passed in 7.83s**,
  `/private/tmp/weather-training-all.log`. The focused tests include a tiny real
  XGBoost save/reload and fake-model probes which inspect actual fit/calibration
  rows. Fixtures and artifact paths are temporary, not production training.
- Mypy: **3 source files**, no issues. Ruff and `git diff --check`: passed.
- Full repository `just pre-push` and independent review follow this checkpoint.

Reproduce the domain suite from this worktree:

```bash
PYTHONPATH=src RENV_CONFIG_AUTOLOADER_ENABLED=false \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/weather -o addopts= -q --tb=short
```

## Operational limits

Training into the existing default `models/weather_v1` / `weather_v2` directories
now refuses; an operator must select a fresh output path. The CLI's existing
registration behavior is unchanged and cannot grant the missing compact-target
manifest. Existing artifacts and serving behavior were not edited. Source fixes
do not repair old fits, old scores or historical ledger rows.

Corrected compact training still requires frozen final-report labels matching
station/product/metric/date and original issue-pinned forecasts matching the
declared location. It also needs independently evaluated forecast-to-event
projection and review before any compatible manifest can be issued. This change
establishes neither empirical performance nor authorization to activate it.


## Independent review and full gate receipt

Independent source review at `f5feace3719659ca623697369d2d61d72159d134`
found **no blocking findings** and reran **67 focused tests**, including the tiny
real classifier save/reload. The unchanged raw review is retained at
[reviews/2026-09-16-weather-training-integrity.md](reviews/2026-09-16-weather-training-integrity.md).

The first full gate exposed a new test helper import that worked under
`python -m pytest` but failed under the repository's pytest entry point. The
recording test double is now local to its test module; no production source
changed. Its importlib-mode focused rerun passed **17 tests**. The red full log
remains at `/private/tmp/weather-training-prepush.log`.

At **`85f66e16`**, full `just pre-push` exited **0** with the required environment:
**932 affected weather tests passed**, mypy checked **3 source files**, all
repository lint/config/docs/civil-day/migration/wiring/workflow/session gates
passed, and the installed OCaml build/test leg executed successfully. Existing
informational baseline warnings remained visible; none was suppressed or newly
waived. Final log: `/private/tmp/weather-training-prepush-2.log`.

```bash
PATH=/Users/dro/rice/sibyl/.venv/bin:/Users/dro/.opam/default/bin:/Library/Developer/CommandLineTools/usr/bin:/opt/homebrew/bin:/usr/bin:/bin \
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk \
LIBRARY_PATH=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk/usr/lib:/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
BASE_REF=72be151afd1ee3f54f6a37770fd168936fdf9e1d \
UV_PROJECT_ENVIRONMENT=/Users/dro/rice/sibyl/.venv UV_NO_SYNC=1 \
UV_CACHE_DIR=/private/tmp/sibyl-audit-uv-cache \
RENV_CONFIG_AUTOLOADER_ENABLED=false PYTHONPATH=src just pre-push
```

The uncached OCaml leg recorded **117 suites / 1538 tests**. Temporary
localhost/Unix-domain test binds were authorized for verification. No production
operation, live DB migration, push or deployment occurred.
