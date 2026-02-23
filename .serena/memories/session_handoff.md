# Session Handoff

## Last Completed: E4 — Phase 4a+4b Regime-MOE Stacker + Regime-Aware Conformal (2026-02-23)

### What was built
Per-regime CatBoost meta-stacker ensemble and per-regime conformal prediction, replacing single global stacker/conformal with regime-routed specialists.

### Changes
1. **`src/sibyl/learning/regime_moe_stacker.py`** (NEW, ~275 LOC) — `RegimeMOEStacker` + `RegimeMOEConfig`: 3 per-regime CatBoost stackers (7 features, hmm_regime excluded) + 1 global fallback (8 features). Routes by hmm_regime; NaN/unknown→global. Min 20 samples per regime. Save/load via directory with per-stacker .cbm files.
2. **`src/sibyl/learning/conformal_prediction.py`** (+212 LOC) — `RegimeConformalPredictor` + `RegimeConformalConfig`: per-regime AdaptiveConformalPredictors (bear α=0.15 wider, neutral α=0.10, bull α=0.05 tighter) + global SplitConformalPredictor fallback. Save/load JSON.
3. **`src/sibyl/learning/catboost_stacker.py`** — Made `feature_names` configurable (backwards compatible, defaults to 8-feature list). Per-regime stackers pass 7-feature list.
4. **`src/sibyl/domains/crypto/trainer.py`** (+190 LOC) — `_compute_regime_labels()` (GaussianHMM on ret_1d, states sorted by mean return: bear=0/neutral=1/bull=2), `_fit_regime_moe_stacker()`, `_fit_regime_conformal()`, `use_regime_moe`/`use_regime_conformal` params on `train()`, save both artifacts.
5. **`src/sibyl/domains/crypto/model.py`** (+82 LOC) — Load regime_moe + regime_conformal in `load()`, route in `predict_full()` (Regime-MOE > global CatBoost > Dirichlet, regime-conformal > global conformal).
6. **`src/sibyl/cli/__init__.py`** — `--regime-moe` and `--regime-conformal` typer.Option flags on train command.
7. **Tests** (4 new files, +34 tests): test_regime_moe_stacker.py (10), test_regime_conformal.py (11), test_regime_moe_training.py (6), test_catboost_stacker.py (+4), test_model.py (+3).

### Verification
- 4354 unit tests pass, 50 deselected (integration)
- ruff: 0 errors
- 235 source files (225 Python + 7 R + 3 SQL) + 27 deploy files

### Current state
- Branch: `main` (merged from `feature/regime-moe-conformal`, worktree cleaned up)
- 4354 unit tests + 50 integration (all passing)
- 235 source files + 27 deploy files
- Research registry: 31/60 implemented, 29 proposed
- Trained models: NFL v3 (production), Crypto v6 (production), Crypto v7 (experimental A/B)

### Natural next steps (from improvement roadmap)
- **Phase 1**: Settlement analysis after 48-72h soak (compare v6 vs v7 Brier/ECE/edge)
- **Phase 4b**: Automated alpha decay detection
- **Train with regime-MOE**: `sibyl train crypto --regime-moe --regime-conformal` to test new ensemble
