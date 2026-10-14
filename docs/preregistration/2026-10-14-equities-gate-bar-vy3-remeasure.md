# Pre-registration: the equities gate bar re-measured under val_years=3 (8 seeds, best-of-8)

**Status:** REGISTERED 2026-10-14 (operator decisions, verbatim: "yes the re-measure"; "8 seeds, best-of-8 (Recommended)"). Declared before any run. The driver is scripts/remeasure_equities_gate_bar.py (PR #2559).

Operator decisions, 2026-10-14 (verbatim in ../operator_decisions_1900Z_verbatim.md):
- "yes the re-measure"
- "8 seeds, best-of-8 (Recommended)"

## Fixed in advance
- **Recipe:** the v7 recipe as the weekly retrain runs it after #2539:
  `sibyl train equities --val-season 2026 --ranker lambdarank --horizon 252 --boruta --val-years 3`.
  Everything else stays at the trainer defaults that run used (equities_v7_vy3, 2026-10-12, provenance shared_calendar_cross_section).
- **K = 8 seeds:** {42, 1, 2, 3, 4, 5, 6, 7}. 42 is the seed the original bar's run used (inferred from the pre-#1644 trainer hardcode).
- **Data:** ONE frozen byte-level copy of gmk's data/equities, taken before the first run, with a sha256 manifest. Every seed reads that copy. data_end_date is derived once and is the same for all 8.
- **Determinism:** lgbm_deterministic=True. A repeatability check (seed 42 trained twice, outputs byte-equal) gates the 8-seed run.
- **Bar statistic:**
  - gate_bar_rank_ic = the MAX of the 8 runs' metrics.rank_ic;
  - gate_bar_rank_ic_ir = the MAX of the 8 runs' metrics.rank_ic_ir. Taken separately; it may come from a different seed than the IC max.
  - gate_bar_val_years = 3.
  - gate_bar_basis = shared_calendar_cross_section.
- **PROMOTE_RATIO stays 0.95** (equities_gate unchanged by this re-measure).
- **The old bar is kept verbatim** in the metadata as history (2026-08-03, val_years 1, the best of 10 recipe draws).
- **Tournament (D4, tau default, flagged to the operator):** the tournament keeps its own 0.0563 bar, which is its own geometry. The 8 runs are also filed as VS-20 dispersion input.
- **A run that FAILS** (a train error, or an empty train set) is a FAILED draw. It is reported, never re-rolled and never dropped silently. If more than 1 of 8 fail, stop and report before setting any bar.

## Order
1. **S3:** a driver PR (seed and data-dir flags; repeatable runs).
2. **S2:** freeze the data copy on gmk.
3. **S4:** the repeatability check.
4. **S5:** the 8 seeds, overnight on a weekday, clear of the RSI round windows (Sun 20:00 – Mon 04:30 EDT) and the 12:30–17:00Z quiet window.
5. **S6:** re-score the deployed v7 on the same frozen store and window (reporting only, per ADR-028).
6. **S7–S9:** one PR with the metadata, the docs restating 0.0563/1.88, and an ADR-028 amendment.

## Expected chance-promotion rate under the chosen statistic
About 5–10% per weekly run, from the workflow's Gaussian model of the measured scatter (v111_status/equities-remeasure). The model is an [UNVERIFIED] assumption.

## Known differences, declared before the runs
- **Data window.** The bar's 8 runs end at ONE derived data_end_date (the frozen copy's 90%-coverage rule, as in VS-10's snapshot_store). The weekly retrain trains on all history up to its run date (data_end_date=None). The gate compares IC/IR ratios, not identical windows; this difference is accepted and recorded, not corrected.
- **Macro inputs.** The trainer reads FRED macro data and writes training_panel.parquet relative to its working directory (equity_feature_assembly.py:197, trainer.py:2388), not data_dir. Each draw therefore runs in a mirrored working directory whose data/equities points into the frozen copy (minus the panel file). This keeps the macro inputs frozen too, and keeps the live panel untouched.
- **PG-adopted features (a requirement, declared 2026-10-14 in PR #2559's fold-1, before any run).** The recipe must inject no PG-adopted features. Their values are computed from PG at train time, not from the frozen copy. Measured `injected_adopted_features: []` in equities_v7_vy3's metadata.json on gmk (read-only, 2026-10-14T20:34:17Z). The driver refuses a bar otherwise: a draw that injects any feature stops the run with no bar, and a draw that does not record the list is INVALID.
