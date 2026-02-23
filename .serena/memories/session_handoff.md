# Session Handoff

## Last Completed: D8 — Research Quick Wins (2026-02-22)

### What was built
Implemented 3 independent research registry items, moving registry from 28/38 → 31/38 implemented.

1. **Target Permutation Feature Test** (`domains/shared/feature_testing.py`): Trains XGBoost on permuted targets to build null distribution of feature importances, computes per-feature p-values. `target_permutation_test()` returns `PermutationResult` with `significant`/`insignificant` properties. Wired into crypto trainer as opt-in `use_target_permutation=True`.

2. **Wasserstein-Kelly DRO Sizing** (`trading/wasserstein_kelly.py`): L1 Wasserstein ball worst-case Kelly. `p_worst = max(0, p - radius)`, then KL-divergence bounded Kelly on p_worst. Radius estimated from Venn-ABERS interval width > ensemble_std > domain default, with min floor. Integrated into DirectionalStrategy as top-level if/elif/else branch (before Bayesian/point Kelly) via `use_wasserstein_kelly=True`.

3. **SHAP Drift Monitoring** (`monitoring/shap_monitor.py`): Per-feature KS test on SHAP value distributions. `SHAPMonitor` stores reference SHAP values, `check_drift()` compares current vs reference. `from_model()` classmethod for XGBoost TreeExplainer. Save/load via .npz. No AlertManager wiring yet (standalone).

### Files created (6)
- `src/sibyl/domains/shared/feature_testing.py` — PermutationResult, target_permutation_test()
- `tests/unit/domains/shared/test_feature_testing.py` — 10 tests
- `src/sibyl/trading/wasserstein_kelly.py` — WassersteinKellyConfig, wasserstein_kelly(), estimate_radius()
- `tests/unit/trading/test_wasserstein_kelly.py` — 14 tests
- `src/sibyl/monitoring/shap_monitor.py` — SHAPMonitor, SHAPDriftResult, SHAPFeatureDrift
- `tests/unit/monitoring/test_shap_monitor.py` — 10 tests

### Files modified (3)
- `src/sibyl/domains/crypto/trainer.py` — `use_target_permutation` param in train()
- `src/sibyl/trading/directional.py` — 3 DirectionalConfig fields + Wasserstein-Kelly branch in _compute_quantity()
- `research/registry.json` — 3 items → "implemented"

### Current state
- Branch: `main`, all merged
- 4115 unit tests (all passing, 2 pre-existing HMM failures, 3 skipped), 50 integration
- 230 source files (220 Python + 7 R + 3 SQL)
- Research registry: 31/60 implemented, 29 proposed (P3 expansion added 22 new items)
- ruff: 0 errors

### Natural next steps (not committed to)
- Train crypto v7 with conformal + CatBoost stacker + Wasserstein-Kelly artifacts
- Remaining P3/P4 research items (7 proposed: stacking-ensemble, tabpfn-ensemble, regime-moe, tail-gan, drawdown-prediction, ppo-strategy-tuning, tft-crypto)
- Wire SHAPMonitor into FeatureHealthChecker or AlertManager
- End-to-end paper trading validation with new risk/allocation stack
- Wire `configure_logging()` into `train`, `backtest`, `calibrate` commands
