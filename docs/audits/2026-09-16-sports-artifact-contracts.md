# Sports training, serving and promotion contracts

Date: 2026-09-16. Successor to sports draft #2215, based on
`e8cb0456f324f2e2fb68316585c248c6c297dfcb`. This is a source and offline-fixture
audit. No registered artifact was retrained, rewritten, promoted or deployed;
no live database or service was changed.

## Scope and overlap

Owned scope: NFL/MLB/NHL trainers, models, sports artifact helpers and the sports
promotion gate. Common FeatureStore, factory and execution source were not
changed. The existing feature-injection wiring test was updated for the new
sports helper. Root owns retrainer callers and consumes the new optional
`SportsPromotionDecision.serving_restart` result.

Upstream main was checked at `87925f6dffcc4e2a32b835659f1df17f3b190095`;
its changes since audit base `4213fe4c` did not overlap these model/trainer/
FeatureStore/promotion paths. Open PR file overlap was only predecessor #2215.
Serena was unavailable in this tool session; targeted source reads and symbol
searches were used. The tracked design and implementation plan are under
`docs/superpowers/` with this date.

## Confirmed faults and repairs

### S1: NFL calibrated a different score from the served ensemble

Before this change, calibration fitted the primary classifier, while serving
averaged seed files 43–46. The primary was absent from the served mean. Neither
the member list nor calibrator input basis was saved. A real small fit reproduced
different saved calibration scores on all 16 calibration rows (maximum absolute
difference about 0.1095) and a served probability of about 0.188685 instead of the
declared five-member calibrated probability of about 0.161934.

New bundles explicitly name the primary plus seeds 43–46. Training and serving
share `mean_win_score`; both beta and Venn-Abers fit that raw mean. The manifest
pins member filenames, calibration input, feature order, frozen formulas and
SHA-256 digests of the model/calibrator/metadata/evidence files. Loaders verify
the manifest and the actual XGBoost feature schema for every head and member.
An existing calibrated NFL seed ensemble without this contract refuses loading
and requests an offline refit. Its saved calibrators are never relabeled.

Evidence: `src/sibyl/domains/nfl/trainer.py:576`,
`src/sibyl/domains/nfl/model.py:193`,
`src/sibyl/domains/shared/sports_artifacts.py:154`,
`src/sibyl/domains/shared/sports_artifacts.py:209`.

### S2: Adopted training features were absent from serving

All three trainers could append adopted FeatureStore formulas, while the model
path ran native extractors only. A missing trained column could become NaN and
remain below the aggregate starvation threshold. Reading today's FeatureStore
at inference would also change the semantics of an already registered model.

The sports helper snapshots the latest adopted, non-deprecated definitions at
training time. It freezes dependency-ordered pointwise formulas in the artifact
and executes the same one-row evaluator during batch training and serving.
Supported functions are `ratio`, `sign`, `log`, `abs`, and `clip` with constant
bounds. Rolling/history-dependent formulas, unsupported syntax, unresolved
dependencies and cycles are excluded from new training. Serving never queries
the mutable catalog. Missing trained names or recipe inputs cause abstention;
present nullable native values retain the existing missing-value behavior.

Tests use actual FeatureStore catalogs, mutate a formula after training, and
fit/save/load/serve real XGBoost bundles through all three actual trainer and
model boundaries. External feature extraction and data queries use deterministic
fixtures. Parser metadata reaches the real prediction path.

Evidence: `src/sibyl/domains/shared/sports_artifacts.py:79`,
`src/sibyl/domains/shared/sports_artifacts.py:137`,
`src/sibyl/domains/nfl/model.py:549`,
`src/sibyl/domains/mlb/model.py:649`,
`src/sibyl/domains/nhl/model.py:710`,
`tests/unit/domains/test_sports_feature_roundtrip.py:15`.

### S3: Evaluation overlapped calibration and promotion trusted summaries

NFL evaluated the complete validation partition, including its calibration
rows. MLB/NHL used the calibration partition for their reported metrics. These
were raw primary scores, while serving applied calibration. The promotion gate
trusted registry metrics and `n_val`, without proving that candidate and floor
used the same labeled games or static score transform.

NFL calibrates on roughly the earlier 40% of validation games and evaluates on
the latest roughly 60%; its early-stopping rows remain carved from training.
MLB/NHL use chronological roughly 60% early stopping, 20% calibration, and 20%
final evaluation partitions. Fractions choose the nearest whole-group boundary:
NFL season/week groups and MLB/NHL provider game dates never span partitions.
Unsplittable validation sets fail. Reported gated metrics apply the static moneyline serving transform:
raw member mean, optional beta calibration, then clipping to [0.01, 0.99]. Raw
primary metrics remain explicitly named diagnostics. Metadata `n_val` reports
the final evaluation count, with `n_val_total` preserving the partition size.

`sports_validation.json` contains actual per-row evidence: game IDs, binary
labels, served probabilities, and excluded training/early-stop/calibration game
IDs. It is hash-bound to the model bundle. The fixture MLB/NHL fit has 120 games:
the final eight are evaluation rows; the preceding 112 IDs are excluded. The
promotion fixture has 80 evidence rows and deliberately claims `n_val=9999` in
the registry; a minimum of 100 correctly refuses it.

The gate verifies artifact bytes, recomputes accuracy/AUC/Brier and sample count
from the saved rows, and requires identical game ID/label mappings and score
contracts for the candidate and each applicable complete historical floor.
Different row ordering is allowed; different games, changed labels, fit/calibration
overlap, missing evidence and tampering refuse promotion. Legacy floors are not
dropped to let a new artifact bootstrap. Existing threshold, basis-epoch,
historical-floor and incumbent live-window policy remains in force.

Evidence: `src/sibyl/domains/nfl/trainer.py:418`,
`src/sibyl/domains/nfl/trainer.py:597`,
`src/sibyl/domains/mlb/trainer.py:490`,
`src/sibyl/domains/nhl/trainer.py:365`,
`src/sibyl/domains/shared/sports_validation.py:19`,
`src/sibyl/domains/shared/sports_validation.py:81`,
`src/sibyl/domains/shared/sports_validation.py:148`,
`src/sibyl/autopilot/sports_promotion.py:536`,
`src/sibyl/autopilot/sports_promotion.py:847`.

### S4: Artifact reuse and a pruning edge could misstate model identity

All sports trainers now require a fresh output directory before querying data
or fitting. Existing model/calibration/metadata files cause `FileExistsError`,
preventing stale calibrator carryover or overwriting historical bundles. The
MLB/NHL pruning path also retains the actual full feature list when the proposed
subset is too small to trigger retraining. Load-time checks compare the feature
order against the real serialized booster, including a regression that changes
and re-seals a manifest with the wrong order.

Evidence: `src/sibyl/domains/shared/sports_artifacts.py:28`,
`tests/unit/domains/nfl/test_artifact_score_contract.py`.

## Verification

Meaningful red tests preceded the repairs. The final eight promotion tests were
also replayed against the baseline `e8cb0456` promotion module in memory:
**8 failed**. Seven old paths accepted incompatible/missing/overlapping evidence
or an inflated registry count; the other incorrectly trusted misleading
registry metrics over the saved serving rows. Only temporary registries were
used; the existing pytest restart guard refused service commands.

The first review checkpoint passed **2,583 tests in 11.48s** with three warnings (two
existing MLB frame deprecations and one single-class AUC warning from a small
NFL fixture). The gate independently refuses one-class evaluation evidence.

```bash
RENV_CONFIG_AUTOLOADER_ENABLED=false \
PYTHONPATH=/private/tmp/sibyl-sports-artifacts-20260916/src \
/Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/nfl tests/unit/domains/mlb tests/unit/domains/nhl \
  tests/unit/domains/shared/test_sports_artifacts.py \
  tests/unit/domains/test_sports_feature_roundtrip.py \
  tests/unit/domains/test_sports_prediction_contracts.py \
  tests/unit/domains/test_sports_validation_time.py \
  tests/unit/learning/test_feature_injection.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/autopilot/test_bootstrap_floor.py \
  tests/unit/autopilot/test_serving_restart.py \
  tests/unit/autopilot/test_sports_validation_gate.py \
  -o addopts= --disable-socket --allow-unix-socket -q --tb=short
```

The four new contract/evidence test files also passed separately: **28 passed**
with sockets disabled. Ruff check and format check passed for all 21 changed
Python files; mypy passed for all nine changed source files;
`scripts/audit_docs_coverage.py --check` and `git diff --check` passed. The NFL
README now documents `season_week.py` and its canonical season/week role,
resolving the previously reported documentation coverage blocker.

### Independent review correction R1

Root's raw review `/private/tmp/sibyl-sports-artifacts-review-root.md` found
temporal lookahead at checkpoint `a0b337cff8d31846b2e270ca470775d9356edde6`:
although disjoint, NFL evaluation rows preceded the calibration rows. The final
split now puts calibration first and keeps whole date/week groups intact for
all three sports. Date-only provider labels are accepted; missing, intraday or
zone-bearing values are refused instead of guessing their calendar.

Seven new tests failed before correction: the three real fits reproduced early
NFL evaluation and split MLB/NHL dates; four helper-contract cases lacked the
new boundary validator. After correction, saved Venn-Abers scores match actual
boosters on the expected earlier calibration groups, and evaluation evidence is
strictly later. The tied-group fixture has 14 calibration/26 evaluation rows
for NFL and 21 early-stop/14 calibration/5 evaluation rows for MLB/NHL.

The final affected suite including these regressions passed **2,590 tests in
10.66s**, with three existing deprecation warnings. Mypy passed all four source
files in this correction and the civil-day basis gate reported no new unnamed
derivations. No saved historical artifact or evidence was rewritten.

Full `just pre-push` passed against base `e8cb0456f324f2e2fb68316585c248c6c297dfcb`:
**12,684 passed / 492 skipped** in the parallel package suite, then **64 passed /
25 skipped** in its serial group. Ruff checked all 3,304 Python files and mypy
passed the nine changed source files. Configuration, civil-day, wiring,
documentation, generated-map and other repository gates passed. OCaml was
explicitly skipped because this test environment has no `dune`; no OCaml source
changed. Generated module-map and statistics were refreshed with their scripts.

The first sandbox run had only two existing crypto AF_UNIX bind failures
(`EPERM`). The same full command passed with permission for temporary local
Unix sockets; pytest's external network blocking remained enabled. Environment:
`UV_PROJECT_ENVIRONMENT=/Users/dro/rice/sibyl/.venv`, `UV_NO_SYNC=1`,
`UV_CACHE_DIR=/private/tmp/sibyl-audit-uv-cache`, worktree `src` plus isolated
DuckDB on `PYTHONPATH`, project Python first on `PATH`, and
`DEVELOPER_DIR=/Library/Developer/CommandLineTools`. No dependency installation,
gate bypass, service restart or deployment was used.

Existing threshold/window/restart tests have dummy head files and use the named
`registry_metric_policy_evidence` fixture to isolate their policy assertions.
The new artifact/evidence regressions do not use that fixture: they exercise
real serialized boosters, manifests, sidecars, temporary registries and the
actual promotion gate.

## Remaining limits and operational consequences

- Calibrated legacy NFL ensembles need an offline refit before this loader can
  serve them. Legacy adopted features cannot be guessed from today's catalog.
- Legacy comparison floors lack the new evidence. Promotion remains blocked
  until an authorized offline evaluation/refit and any necessary operator
  baseline decision establish compatible evidence. No backfill or baseline
  change is included. Changing evaluation game sets between retrains also holds
  the comparison; the gate never cherry-picks an intersection.
- Smaller honest evaluation partitions can fail the existing minimum sample
  requirement. Thresholds were not lowered to compensate.
- The static score contract does not certify optional Bayesian blends, adaptive
  settlement calibration, or other runtime overlays. It is not an assertion
  about loaded production processes or live profitability.
- Native extractor source code is not versioned into the manifest. The contract
  pins native feature names/order and adopted formula definitions, not every
  future implementation change to a native feature.
- Evidence is produced by the trainer and hash-bound to its artifact; the gate
  does not reconstruct historical feature rows from a database. Digests detect
  accidental artifact changes, not a malicious party rewriting all evidence
  and digests together.
- Directory writes are not a transactional publication or concurrent-writer
  lock. The manifest is written after its consumed files; incomplete or changed
  bundles fail validation. Operational publication remains separately owned.
- Research multi-target artifacts remain outside the supported three-head
  serving contract. No live retrain, migration, restart, registry promotion or
  deployment was performed.
