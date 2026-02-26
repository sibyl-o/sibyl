# Session Handoff

## Last Completed: L1 Microstructure + Calibration + Execution Foundations (2026-02-25)

### What was built

**5 research items implemented** across 3 categories (microstructure, deep_learning, execution):

1. **LiquidityFeatureExtractor** (`src/sibyl/domains/crypto/features/liquidity_features.py`): Amihud (2002) illiquidity + Roll (1984) spread. 4 features (20d/60d windows), interval-aware via `_bars()`. Wired into CryptoFeatureExtractor, crypto features 93→97. +27 tests.

2. **KyleLambda** (`src/sibyl/execution/kyle_lambda.py`): Kyle (1985) rolling OLS price impact estimator. Ridge-regularized, ring buffer via deque, R² tracking, save/load JSON. Standalone module (future: feed into PropagatorCostModel or as feature). +26 tests.

3. **TemperatureScaler + FocalLoss** (`src/sibyl/learning/neural_calibration.py`): Guo (2017) temperature scaling (single-param post-hoc calibration, T clamped [0.01, 20.0]) + Lin (2017) focal loss (γ-downweighted easy examples). Torch-optional: fit() requires torch, transform() is pure math. Follows tail_gan.py import guard pattern. +34 tests.

4. **AlmgrenChrissScheduler** (`src/sibyl/execution/almgren_chriss.py`): Almgren-Chriss (2001) optimal execution. sinh closed-form trajectory, urgency parameter κ, TWAP fallback for risk-neutral, integer rounding with last-step residual. Expected cost + variance + objective. +37 tests.

5. **Registry updates**: amihud-illiquidity, roll-spread, kyle-lambda (microstructure), neural-calibration (deep_learning), almgren-chriss (execution) → all marked "implemented".

### Code quality fixes applied
- Roll spread: non-finite returns → NaN immediately (not boolean mask filtering which destroys temporal adjacency)
- CryptoFeatureExtractor: LiquidityFeatureExtractor cached in `__init__()` (was re-instantiated per call)

### Previous session: K1 v9 Training + Paper Validation

Crypto v9 trained (51 features, 77.47% acc, 0.879 AUC, PBO 0.800). Paper trading v9 deployed. P5 research scoped (72 proposed items).

### Verification
- 5352 unit tests pass, 50 deselected (integration)
- ruff: 0 errors
- All documentation synced (CLAUDE.md, MEMORY.md, SESSION_LOG.md, Serena memories)

### Current state
- Branch: `main`
- 5352 unit tests + 50 integration (all passing)
- Research registry: 138 items (70 implemented, 67 proposed, 1 superseded)
- Source: 264 files + 26 deploy
- ~73K LOC src, ~77K LOC tests
- Crypto features: 97 (83 base + 4 liquidity + 5 vol surface SVI + 5 CUSUM)

### Natural next steps
- **L2: Observability & Measurement** — data-quality-monitoring, live-pnl-attribution, slippage-attribution, post-trade-tca, latency-aware-execution
- **L3: Model Architecture Upgrades** — patch-tst, mamba-ssm, tft-v2, uncertainty-decomposition
- **Paper trading validation**: Monitor v9 paper performance, accumulate trade logs
- **PPO bootstrap**: After 50+ trades, train PPO offline from v9 trade logs
- **Go-live**: After paper validation passes, deploy with `configs/live_crypto.toml`
