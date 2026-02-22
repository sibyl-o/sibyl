# Session Handoff

## Last Completed: D5 — Wire Orphaned Research Modules (2026-02-22)

### What was built
Wired 7 orphaned research modules into the production pipeline (they existed as standalone code with tests but were never instantiated by the factory).

1. **PCA/AE Drift Detectors → RiskManager** (risk_manager.py, factory.py): RiskManager now accepts+forwards `autoencoder_detector`/`autoencoder_feature_names` to FeatureHealthChecker (was a facade gap). Factory loads `pca_drift.json` and `autoencoder_drift.json` from model directories when artifacts exist, with graceful fallback.

2. **Boruta/Denoise/PBO → Crypto Trainer** (trainer.py): Three opt-in flags: `use_boruta=True` (BorutaSHAPSelector replaces threshold pruning, ImportError fallback), `denoise=True` (SavitzkyGolayDenoiser on X_train pre-fit), `compute_pbo=True` (CPCVSplitter post-hoc PBO diagnostic in metrics).

3. **ContextualStrategySelector → SettlementBus** (factory.py): When `contextual_bandit.enabled=True`, creates ContextualStrategySelector (extends Thompson), subscribes to SettlementBus for learning, attaches as `trader._strategy_selector`.

4. **CrossExchangeArbStrategy**: Confirmed already wired via `create_arb_trader()` — no changes needed.

### Files modified (5)
- `src/sibyl/risk/risk_manager.py` — autoencoder_detector/feature_names params, forward to FeatureHealthChecker
- `src/sibyl/cli/factory.py` — load PCA/AE from model dirs, create_risk_manager params, strategy selector wiring
- `src/sibyl/domains/crypto/trainer.py` — use_boruta, denoise, compute_pbo flags in train()
- `tests/unit/cli/test_factory.py` — +11 tests (drift detectors, strategy selector)
- `tests/unit/domains/crypto/test_trainer.py` — +6 tests (denoise, boruta, PBO)

### Current state
- Branch: `main`, committed as `ca88fa5`
- 4003 unit tests (4000 passing, 3 skipped), 58 integration
- 227 source files
- ruff: 0 errors

### Natural next steps (not committed to)
- Train crypto v7 with conformal + CatBoost stacker artifacts
- Remaining P3 research items (10 proposed)
- End-to-end paper trading validation with new logging + risk/allocation stack
- Wire `configure_logging()` into `train`, `backtest`, `calibrate` commands
- Migrate ClaudeSignalValidator/AlertManager caches to TTLCache