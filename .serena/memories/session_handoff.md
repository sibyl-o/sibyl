# Session Handoff

## Last Completed: H8 — Propagator Impact Model (2026-02-24)

### What was built (H-series: Alpha, Risk, Ensemble, Execution)

**H1**: Vol surface fitting — SVI parameterization (Gatheral 2004) on Deribit options chains, 5 new features (ATM variance, skew, curvature, min-variance moneyness, smile width), crypto features 83→88. (+28 tests)

**H2**: Dollar/volume bars — DollarBarAggregator + VolumeBarAggregator (De Prado AFML Ch.2), 4 dollar bar features (duration_var, volume_clock, return_autocorr, buy_imbalance), CryptoDataStore trades/bars persistence. (+39 tests)

**H3**: Drawdown prediction — DrawdownPredictor (XGBClassifier on 9 daily metrics), kelly_scale() defensive sizing, factory wiring + RiskConfig fields. (+42 tests)

**H4**: Dynamic POT-EVT — EWMA-weighted GPD refit (fit_weighted), CVaRGate refit_interval_trades gating + ewma_halflife_days. (+~30 tests)

**H5**: TabPFN ensemble — TabPFNExpert (in-context learning wrapper), 4th expert in DirichletStacker, optional dep. (+35 tests)

**H6**: Marchenko-Pastur denoising — denoise_covariance() (RMT noise eigenvalue replacement), wired into BlackLittermanAllocator (default on). (+35 tests)

**H7**: Implementation shortfall — ImplementationShortfallTracker (Perold/Bacidore decomposition: delay + impact), TradeLogger.log_benchmark(), `sibyl execution-report` CLI. (+36 tests)

**H8**: Propagator impact — PropagatorModel (Bouchaud power-law transient decay: G(v,t) = eta * v^delta * t^(-gamma)), PropagatorCostModel (extends DynamicCostModel), OLS calibration. (+37 tests)

### Verification
- 5088 unit tests pass, 50 deselected (integration)
- ruff: 0 errors

### Current state
- Branch: `main` (all merged and pushed)
- 5088 unit tests + 50 integration (all passing)
- Research registry: 66 items (61 implemented, 5 proposed)
- Source: 256 files (246 Python + 7 R + 3 SQL) + 25 deploy
- ~71K LOC src, ~75K LOC tests

### Natural next steps
- **Remaining proposed items**: PPO strategy tuning, TFT-crypto, CUSUM structural breaks (re-scoped), tail-GAN, stacking-ensemble
- **Live trading readiness**: End-to-end paper test with all H-series features enabled
- **Model retraining**: Crypto v8 with 88 features + dollar bar features + TabPFN expert
