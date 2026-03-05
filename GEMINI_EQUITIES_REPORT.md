# GEMINI — Equities Session Report (Alpha Optimization, Simplicity-First)
**Date**: 2026-03-05  
**Status**: Steps 1-7 implemented and committed (plan execution + review + follow-up fixes)

## Executive Summary
This session shifted equities work from feature expansion to disciplined alpha optimization under a strict no-complexity-increase mandate.  
We executed a sequential 10-step plan through Step 7, with separate commits per step, added deterministic research tooling (universe builder, feature quality audit, constrained sweep, robustness gate), and performed code-review passes with follow-up fixes.

Core outcome:
- Governance and evaluation framework is now in place.
- Baseline model `equities_v6` fails robustness gate (`pass=false`).
- Architecture complexity stayed fixed (XGBoost-only path preserved).

## Session Objectives (User-directed)
1. Review recent equities changes, docs, and commits.
2. Fix identified regressions and stale tests.
3. Execute alpha optimization plan sequentially with commits.
4. Run `/review` and apply follow-up fixes.
5. Document all session work in this report.

## Initial Review Findings and Fixes
### Early findings (before optimization plan)
1. CLI passed invalid non-v6 mode (`classification` vs expected `binary`/`cross_sectional`).
2. Trainer repeatedly loaded grades/growth inside per-date loop (performance regression).
3. Debug `print` remained in trainer path.
4. Extractor tests still asserted old feature count (`186`), but extractor had `191`.

### Fix commit
- `565b1a9` — **Fix equities v6 regressions and update extractor counts**
  - `src/sibyl/cli/__init__.py`
  - `src/sibyl/domains/equities/trainer.py`
  - `tests/unit/domains/equities/test_extractor.py`

Validation:
- Targeted tests: `216 passed`.

## Sequential Plan Execution (Steps 1-7)
### Step 1 — Baseline lock + rubric
- `77b9b82` — **Equities alpha step1: lock champion baseline and promotion rubric**
- Added plan doc:
  - `docs/plans/2026-03-05-equities-alpha-simplicity-optimization-plan.md`
- Locked champion:
  - `models/equities_v6/metadata.json`
- Established 3-metric rubric:
  - `rank_ic`, `rank_ic_ir`, `long_short_return`.

### Step 2 — Data quality hardening
- `e28efc1` — **Equities alpha step2: add feature quality audit and pruning baseline**
- Added:
  - `scripts/research_equities_feature_quality.py`
  - `reports/equities_feature_quality/*`
- Audit output (bounded run):
  - 191 features audited
  - Keep: 118
  - Drop: 73

### Step 3 — Universe tightening
- `813646d` — **Equities alpha step3: fix liquid universe and wire trainer support**
- Added:
  - `scripts/build_equities_liquid_universe.py`
  - `configs/equities_universe_liquid_v1.txt`
  - `reports/equities_universe_liquid_v1.md`
- Wired trainer/CLI:
  - `--universe-file`
  - `EquitiesTrainerConfig.universe_file`

### Step 4 — Label quality
- `dccdf24` — **Equities alpha step4: harden cross-sectional target quality**
- Added:
  - Per-date winsorization in target builder (`winsor_pct`, default `0.01`)
  - Range/NaN consistency checks in trainer target path
  - New tests in `tests/unit/domains/equities/test_cross_sectional.py`

### Step 5 — Feature simplification
- `610f97d` — **Equities alpha step5: enforce simplified feature allowlist**
- Added:
  - `configs/equities_feature_allowlist_v1.txt` (36 features)
  - CLI/Trainer support: `--feature-allowlist-file`
  - `EquitiesTrainerConfig.feature_allowlist_file`

### Step 6 — Low-complexity hparam sweep framework
- `f2aa91d` — **Equities alpha step6: add constrained hyperparameter sweep runner**
- Added:
  - `scripts/research_equities_hparam_sweep.py`
  - dry-run artifact in `reports/equities_hparam_sweep/run_20260305T094056Z/`

### Step 7 — Robustness gate
- `9fd546e` — **Equities alpha step7: add rolling robustness gate and baseline verdict**
- Added:
  - `scripts/research_equities_robustness_gate.py`
  - artifact: `reports/equities_robustness_gate/run_20260305T133250Z/`
- Baseline verdict (`models/equities_v6`):
  - `window_passes = 1/3`
  - `sector_window_passes = 1/3`
  - `pass = false`

## `/review` Passes and Follow-up Fixes
### Review findings reported
1. Sweep trials were still complexity-heavy (Boruta default on).
2. Robustness gate could be misaligned vs model training config.
3. Rolling windows used fixed 30-day month approximation.
4. Sector robustness metric used pooled Spearman, not per-date IC aggregation.

### Follow-up commit
- `529c36d` — **Fix equities research gates: boruta off, metadata-aligned eval, calendar windows**
- Changes:
  - `scripts/research_equities_hparam_sweep.py`
    - Explicit `use_boruta=False` in trials.
    - Added explicit sweep args for sample/winsor settings.
  - `scripts/research_equities_robustness_gate.py`
    - Calendar month offsets via `DateOffset`.
    - Metadata-aligned evaluation config loading.
    - Sector IC aggregated per-date (instead of pooled correlation).

## Validation and Test Runs
Executed in-session:
- Targeted suites after core fixes:
  - `216 passed`
  - `157 passed`
  - `59 passed`
- Full equities unit suite:
  - `769 passed`, warnings only.

## Key Artifacts Produced
- Governance + plan:
  - `docs/plans/2026-03-05-equities-alpha-simplicity-optimization-plan.md`
- Universe:
  - `configs/equities_universe_liquid_v1.txt`
  - `reports/equities_universe_liquid_v1.md`
- Feature quality:
  - `scripts/research_equities_feature_quality.py`
  - `reports/equities_feature_quality/*`
- Simplified feature policy:
  - `configs/equities_feature_allowlist_v1.txt`
- Hparam research:
  - `scripts/research_equities_hparam_sweep.py`
  - `reports/equities_hparam_sweep/*`
- Robustness gate:
  - `scripts/research_equities_robustness_gate.py`
  - `reports/equities_robustness_gate/*`

## Remaining Open Risks (post-follow-up)
1. Robustness gate currently allows partial universe mode (`--max-tickers > 0`), which is useful for speed but can weaken comparability vs full-universe runs.
2. Sweep script currently runs sequentially and can be long; production-scale sweep orchestration is still pending.
3. Universe builder tracks `fund_rows` but does not yet enforce a hard fundamentals completeness threshold in eligibility logic.

## Final Session Status
- Completed: Step 1 through Step 7 with commit checkpoints.
- Current baseline robustness: **fails** gate.
- Complexity posture: **held constant** (no new model families/vendors/ensembles introduced).
- Next logical phase (not yet implemented in this session): Steps 8-10 (implementability gate, kill-list cadence, strict complexity-budget enforcement at promotion time).
