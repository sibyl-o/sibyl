# Session Handoff

## Last Completed: K1 v9 Training + Paper Validation + P5 Research (2026-02-25)

### What was built

**Crypto v9 trained**: 51 features (from 93), 77.47% accuracy, 0.879 AUC, PBO 0.800. Flags: CUSUM structural breaks, De Prado sample uniqueness weights, Savitzky-Golay denoising, hyperparameter grid search. Walk-forward backtest: 0.919 AUC across 48 monthly periods (2022-2026).

**Crypto v9_rmoe variant**: Same base model + per-regime CatBoost meta-stackers + regime conformal predictors. PBO 0.829 (higher than base). Similar accuracy/AUC.

**Paper trading deployed**: `configs/paper_crypto_v9.toml` created (v9 model, $10K paper bankroll, directional + mean_reversion in SignalEnsemble, VPIN gate, Wasserstein-Kelly). Paper trading running with 9+ positions, checkpoint verified (save/restore working), 39 trade log entries after 6 cycles. Systemd unit at `deploy/systemd/sibyl-paper-crypto-v9.service`.

**Live trading config**: `configs/live_crypto.toml` created ($100 real bankroll, conservative: 1% daily loss cap, 10¢ min edge, 0.10 Kelly cap, 0.50 meta-labeling threshold, mean reversion disabled, 60s poll). Kalshi credentials validated. Dry-run verified.

**P5 research scoping**: 12 new proposed items added to registry (66→78 total). Fills gaps in monitoring (P&L attribution, slippage), portfolio (correlation shock, rebalancing), strategy (regime tactics), execution (VWAP/TWAP, slippage tracking), ensemble (Transformer-XL, multi-task), feature_selection (active learning, RFE stability), risk (tail dependence).

### Verification
- 5213 unit tests pass, 50 deselected (integration)
- Paper trading running 8+ hours without crashes
- Checkpoint: 12 positions, $9,967 equity (-0.3%), kill switch NOT triggered
- All documentation synced (CLAUDE.md, MEMORY.md, SESSION_LOG.md, Serena memories, models/configs/deploy READMEs)

### Current state
- Branch: `main`
- 5213 unit tests + 50 integration (all passing)
- Research registry: 78 items (65 implemented, 12 proposed, 1 superseded)
- Source: 260 files + 26 deploy
- ~73K LOC src, ~77K LOC tests
- Paper trading v9 running (PID active)

### Natural next steps
- **Init 2 completion**: Wait for 24h+ paper trading, verify >= 10 fills, checkpoint restore
- **Init 3: PPO bootstrap**: After 50+ trades in logs/trading_v9/trades.jsonl, install RL deps, train PPO offline, add [ppo_tuner] section to config, restart with --ppo-tuner
- **Init 5: Go-live**: After paper validation passes, do final dry-run with live_crypto.toml, then `uv run sibyl run --config configs/live_crypto.toml --domain crypto`
- **P5 implementation**: 12 proposed items available for future sessions
