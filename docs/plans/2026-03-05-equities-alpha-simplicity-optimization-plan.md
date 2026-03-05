# Equities Alpha Optimization Plan (Simplicity-First)
**Date**: 2026-03-05
**Status**: In Progress
**Goal**: Improve realized alpha without increasing system complexity.

## Operating Rules
- No new model classes, no new data vendors, no new ensembles during this plan.
- Prefer removing weak signals over adding new ones.
- One-in/one-out rule for features if additions are proposed.

## Step 1 — Baseline Lock + Rubric (Complete)

### Champion Baseline (Frozen)
Use `models/equities_v6/metadata.json` as the single comparison anchor:
- `mode`: `cross_sectional`
- `target`: `cross_sectional_rank_21d`
- `sample_frequency_days`: `5`
- `sector_neutral`: `true`
- `vol_adjust`: `true`
- `n_features`: `27`
- Baseline metrics:
  - `rank_ic`: `-0.002457`
  - `rank_ic_ir`: `-0.0175`
  - `long_short_return`: `-0.005877`

### Promotion Rubric (Only 3 Metrics)
A candidate replaces champion only if all conditions hold on the same OOS period:
1. Improves at least **2 of 3**:
   - `rank_ic` (higher is better)
   - `rank_ic_ir` (higher is better)
   - `long_short_return` (higher is better)
2. Does not degrade the third metric by more than `0.001` absolute.
3. Meets minimum viability floor:
   - `rank_ic > 0`
   - `rank_ic_ir > 0`
   - `long_short_return > 0`

### Evaluation Protocol
- Compare only against frozen champion.
- Use fixed temporal split protocol already in trainer.
- No cherry-picked windows; one canonical OOS report per run.

## Step 2 — Data Quality Hardening (Complete)
- Added bounded audit script: `scripts/research_equities_feature_quality.py`.
- Generated audit outputs:
  - `reports/equities_feature_quality/quality_metrics.csv`
  - `reports/equities_feature_quality/recommended_keep.csv`
  - `reports/equities_feature_quality/recommended_drop.csv`
  - `reports/equities_feature_quality/README.md`
- Audit run (2026-03-05):
  - Scope: `20` tickers x `16` dates/ticker (`320` samples)
  - Features audited: `191`
  - Keep: `118`
  - Drop: `73`
- Interpretation:
  - No-complexity alpha gain opportunity is primarily from pruning low-coverage features.
  - We are still above target retained range (`25-40`), so hard pruning continues in Step 5.

## Step 3 — Universe Tightening (Complete)
- Added deterministic universe builder: `scripts/build_equities_liquid_universe.py`.
- Built fixed universe artifact: `configs/equities_universe_liquid_v1.txt` (`120` tickers).
- Selection parameters:
  - Min history: `252` trading days
  - ADV lookback: `63` days
  - Min ADV: `$15,000,000`
  - Max tickers: `120`
- Added summary report: `reports/equities_universe_liquid_v1.md`.
- Wired trainer support for fixed universes:
  - `EquitiesTrainerConfig.universe_file`
  - CLI flag: `sibyl train equities --universe-file <path>`

## Step 4 — Label Quality (Complete)
- Kept single target family: `21d` cross-sectional rank target.
- Added per-date winsorization in target construction:
  - `build_regression_target(..., winsor_pct=0.01)` default.
- Added trainer-level target consistency guards:
  - Fail if target has NaN.
  - Fail if target leaves `[0, 1]` range.
- Exposed winsor config in trainer:
  - `EquitiesTrainerConfig.target_winsor_pct`.

## Step 5 — Feature Set Simplification (Complete)
- Added fixed allowlist artifact: `configs/equities_feature_allowlist_v1.txt` (`36` features).
- Family restriction enforced:
  - Momentum / technical
  - Quality / profitability
  - Valuation / shareholder return
  - Macro regime
- Retained exactly one interaction feature:
  - `quality_momentum_interaction`
- Wired trainer support for deterministic feature subsets:
  - `EquitiesTrainerConfig.feature_allowlist_file`
  - CLI flag: `sibyl train equities --feature-allowlist-file <path>`

## Step 6 — Low-Complexity Hyperparameter Sweep (Framework Complete)
- Added constrained sweep runner: `scripts/research_equities_hparam_sweep.py`.
- Search is intentionally narrow and architecture-preserving:
  - `max_depth`, `learning_rate`, `subsample`, `colsample_bytree`, `reg_alpha`, `reg_lambda`
- Default sweep uses:
  - fixed universe: `configs/equities_universe_liquid_v1.txt`
  - fixed features: `configs/equities_feature_allowlist_v1.txt`
- Dry-run validation artifact created:
  - `reports/equities_hparam_sweep/run_20260305T094056Z/`
- Next action: run non-dry sweep and rank candidates by rubric metrics only.

## Step 7 — Robustness Gate (Complete)
- Added robustness gate runner: `scripts/research_equities_robustness_gate.py`.
- Gate dimensions implemented:
  - `3` rolling OOS windows (`12` months each)
  - sector slices (top `5` sectors by window sample count)
- Baseline run artifact:
  - `reports/equities_robustness_gate/run_20260305T133250Z/`
- Baseline (`models/equities_v6`) gate result:
  - `window_passes = 1/3`
  - `sector_window_passes = 1/3`
  - `pass = false`
- Interpretation: alpha profile is regime-concentrated and not yet robust.

## Step 8 — Implementability Gate
- Include turnover and slippage proxy in every candidate report.

## Step 9 — Weekly Kill List Cadence
- Drop bottom-decile unstable features weekly.
- Promote only if rubric + robustness + implementability all pass.

## Step 10 — Complexity Budget Enforcement
- Freeze architecture and data scope until alpha is consistently positive.

## Commit Sequencing
- Each step lands as a separate commit with explicit before/after metrics.
