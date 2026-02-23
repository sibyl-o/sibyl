# Session Handoff

## Last Completed: D9p2 — CLI Flag Wiring + Crypto v7 Training + A/B Paper Trading (2026-02-23)

### What was built
1. **CLI train flags** — exposed `--boruta`, `--denoise`, `--pbo`, `--target-perm` on `sibyl train` command, wired through `_train_crypto()` → `trainer.train()` via `train_kwargs` dict (eliminated duplicate arg lists for MLflow/non-MLflow paths).

2. **CLI fetch-data extensions** — exposed `--onchain` (Blockchain.com), `--defi` (DeFi Llama), `--options` (Deribit), `--all` (convenience flag) on `sibyl fetch-data`. Added fetch blocks with proper `await close()` on all three new fetchers.

3. **CLI backtest `--cost`** — exposed `--cost` (round-trip cost in cents) on `sibyl backtest`, wired through `_backtest_crypto()` → `backtester.run(cost_per_round_trip_cents=cost)`.

4. **Data refresh** — refreshed all 26 parquet files: OHLCV (BTC/ETH 1d+1h), derivatives (funding), IV, 9 FRED macro series, Fear & Greed, 4 on-chain metrics, stablecoin supply, TVL, options chains (BTC/ETH).

5. **Crypto v7 training** — trained with full advanced stack: diverse ensemble (XGB×3 + LightGBM + CatBoost), hyperparameter tuning, beta calibration, Venn-ABERS, DirichletStacker, CatBoostMetaStacker, conformal predictor. 44 features (80→44 pruned). Boruta fell back to threshold pruning (SHAP/XGBoost base_score version mismatch). PBO=0.857 (high overfit risk).

6. **v7 validation** — backtest with 4¢ cost: Kelly ROI -100% (model doesn't beat market baseline). Calibration audit: ECE=0.040, reliability=0.0019, 8/10 buckets well-calibrated, 2 underconfident. v6 still wins on accuracy (+4.1pp), Brier (-0.026).

7. **A/B paper trading setup** — created `paper_crypto_v6.toml` (control) and `paper_crypto_v7.toml` (experiment) with fully isolated state: separate checkpoints, log dirs, monitor overrides, experiment logs. Default `paper_crypto.toml` reverted to v6.

8. **Systemd unit** — `sibyl-paper-crypto-v7.service` for v7 A/B experiment alongside existing v6 paper trading service.

### Files created (4)
- `configs/paper_crypto_v6.toml` — v6 A/B control config
- `configs/paper_crypto_v7.toml` — v7 A/B experiment config
- `deploy/systemd/sibyl-paper-crypto-v7.service` — v7 systemd unit
- `models/crypto_v7/` — 22 model artifacts (5 ensemble models, calibrators, stackers, conformal)

### Files modified (3)
- `src/sibyl/cli/__init__.py` — 4 train flags, 3 fetch-data sources + --all, --cost backtest param, fetcher close() calls
- `configs/paper_crypto.toml` — model_dir reverted from crypto_v7 to crypto_v6
- `models/registry.json` — crypto_v7 entry (experimental status)

### Current state
- Branch: `main`, all merged
- 4153 unit tests (all passing), 50 integration (50 deselected by default)
- 232 source files (222 Python + 7 R + 3 SQL) + 27 deploy files
- ~62K LOC src, ~60K LOC tests
- Research registry: 31/60 implemented, 29 proposed across 12 categories
- Trained models: NFL v3 (production), Crypto v6 (production), Crypto v7 (experimental A/B)
- ruff: 0 errors

### Key findings
- **v7 doesn't beat v6**: lower accuracy (76.7% vs 80.8%), similar AUC (0.890 vs 0.893), higher PBO (0.857)
- **Kelly ROI -100%**: model can't beat market baseline with 4¢ round-trip cost
- **Boruta/SHAP incompatibility**: shap 0.49.1 + xgboost base_score bracket format causes ValueError; falls back to gain-based pruning
- **OI endpoints down**: OKX 404, Bybit 403 for open interest history
- **Paper trading works**: generates contracts, produces signals, risk gates function, graceful SIGTERM with checkpoint save. Feature health blocks expected (needs aligned hourly data pipeline)

### Natural next steps (not committed to)
- Run A/B paper trading (tmux on laptop until mini PC arrives, not 24/7)
- Fix Boruta/SHAP compatibility (pin shap version or use XGBoost native TreeSHAP)
- Investigate alternative OI data sources (Coinglass, Glassnode)
- Wire `configure_logging()` into `train`, `backtest`, `calibrate` commands
- Implement P3 Tier 1 research items (10 LOW-effort, highest impact)
