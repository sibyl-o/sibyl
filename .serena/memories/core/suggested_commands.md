# Suggested Commands

## Just recipes (preferred dev flow, 2026-07)
```bash
just pre-push        # full local CI mirror (ruff + mypy/pytest on diff + config/OpenAPI/guard drift) — run before EVERY push
just safe-merge [pr] # gated merge: green required checks (integration advisory); --force for billing-blocked checks
just stats-fix       # regenerate GENERATED stats in CLAUDE.md/README.md (never hand-edit)
just hygiene         # weekly hygiene sweep (branches, worktrees, stats)
just audit-wiring    # forgot-to-wire detector + CI ratchet
just dev-up          # local dev bootstrap (db etc.)
```

## Testing
```bash
# Run all tests
uv run pytest tests/ -o "addopts=" -q

# Specific module tests
uv run pytest tests/unit/risk/ -o "addopts=" -q
uv run pytest tests/unit/trading/ -o "addopts=" -q
uv run pytest tests/unit/domains/nfl/ -o "addopts=" -q
uv run pytest tests/unit/domains/nfl/features/ -o "addopts=" -q
uv run pytest tests/unit/domains/nhl/ -q
uv run pytest tests/unit/domains/nhl/features/ -q
uv run pytest tests/unit/learning/ -o "addopts=" -q
uv run pytest tests/unit/domains/mlb/test_ratings.py -o "addopts=" -q
uv run pytest tests/unit/domains/nhl/test_ratings.py -o "addopts=" -q
uv run pytest tests/unit/domains/shared/ -o "addopts=" -q
uv run pytest tests/unit/domains/weather/ -q
uv run pytest tests/unit/domains/crypto/test_options_implied.py -q
uv run pytest tests/unit/monitoring/test_calibration_audit.py -q
uv run pytest tests/unit/trading/test_longshot_fader.py -q
uv run pytest tests/unit/cli/test_factory_learning.py -o "addopts=" -q
uv run pytest tests/unit/risk/test_feature_health_pca.py -o "addopts=" -q
uv run pytest tests/unit/execution/test_microprice.py -o "addopts=" -q

# Single test file
uv run pytest tests/unit/trading/test_strategy.py -v

# Integration tests (requires devdb01 PostgreSQL)
uv run pytest -m integration -v

# All tests (unit + integration)
uv run pytest -o "addopts=" -q
```

## Linting & Formatting
```bash
# Lint
uv run ruff check src/ tests/

# Format
uv run ruff format src/ tests/

# Type check
uv run mypy src/sibyl/
```

## CLI
```bash
uv run sibyl --help
uv run sibyl run --strategy directional --domain nfl --paper
uv run sibyl run --config configs/paper_crypto.toml --domain crypto --paper  # Crypto paper trading
uv run sibyl run --config configs/paper_crypto.toml --domain crypto --paper -y  # Headless (tmux/systemd)
uv run sibyl monitor --dashboard
uv run sibyl validate --signal <json>
uv run sibyl config --show
uv run sibyl markets scan --demo          # Scan Kalshi for NFL markets
uv run sibyl markets event KXSB-26 --demo # Inspect single event
uv run sibyl markets scan --domain mlb    # Scan Kalshi for MLB markets
uv run sibyl markets scan --domain nhl    # Scan Kalshi for NHL markets
uv run sibyl fetch-data --assets BTC,ETH  # Fetch OHLCV + derivatives + IV + macro + F&G
uv run sibyl train crypto                 # Train crypto model (v6: 36 features after pruning)
uv run sibyl train crypto --tune          # Train with hyperparameter grid search
uv run sibyl train crypto --mlflow --experiment my-exp  # Train with MLflow tracking
uv run sibyl train crypto --include-fg    # Include Fear & Greed features (opt-in)
uv run sibyl train crypto --regime-moe   # Train per-regime CatBoost meta-stackers
uv run sibyl train crypto --regime-conformal  # Train per-regime conformal predictors
uv run sibyl train crypto --regime-moe --regime-conformal  # Both regime components
uv run sibyl train crypto --cusum-features                # CUSUM structural break features (5 features)
uv run sibyl train crypto --tail-augment                  # Tail-GAN synthetic stress scenarios
uv run sibyl train crypto --tft                           # TFT temporal ensemble member
uv run sibyl train crypto --chronos                       # ChronosLite tokenized-OHLCV Transformer expert
uv run sibyl train crypto --neural-regime                 # NeuralRegime LSTM soft regime detector
uv run sibyl train crypto --itransformer                  # iTransformer inverted-attention expert
uv run sibyl train crypto --patch-tst                     # PatchTST channel-independent transformer expert
uv run sibyl train crypto --mamba                         # Mamba selective SSM expert
uv run sibyl train crypto --llm-signals                   # Claude-powered LLM signal features (7 features)
uv run sibyl train crypto --sample-uniqueness             # De Prado AFML Ch.4 uniqueness weights
uv run sibyl train crypto --frac-diff                     # Fractional differencing (training-time)
uv run sibyl train crypto --kan                           # KAN (Kolmogorov-Arnold Network) expert
uv run sibyl train crypto --rfe-stability                 # Bootstrap RFE stability selection
uv run sibyl train crypto --target-mode edge_residual     # Edge residual target (XGBRegressor on label-BS_prob)
uv run sibyl train crypto --nan-filter                    # Pre-filter features with <5% availability
uv run sibyl train crypto --consensus                     # Consensus feature selector (10-model voting)
uv run sibyl train crypto --pretrain                      # MAE self-supervised pretraining (Phase 0.5)
uv run sibyl backtest crypto              # Walk-forward backtest (includes Dirichlet combined)
uv run sibyl backtest nfl --train-start 2022 --start-year 2024  # NFL walk-forward backtest
uv run sibyl compare                      # Cross-exchange price comparison (Kalshi vs Polymarket)
uv run sibyl compare --asset BTC --min-diff 5  # Filter by asset and minimum price difference
uv run sibyl compare --output results.json     # Export comparison to JSON
uv run python scripts/validate_dirichlet.py  # Validate Dirichlet stacking vs ML-only and BS-only
uv run sibyl flow crypto-data --assets BTC,ETH  # Prefect: parallel data fetch
uv run sibyl flow crypto-train --val-year 2025  # Prefect: fetch → train → evaluate
uv run sibyl flow crypto-daily            # Prefect: daily fetch + conditional retrain
uv run sibyl report --checkpoint data/paper_state.json  # Performance report
uv run sibyl soak --config configs/paper_crypto.toml    # Soak test
uv run sibyl arb --paper --scan-interval 15             # Cross-exchange arbitrage
uv run sibyl calibrate crypto                          # Calibration audit (Brier decomposition, regime report)
uv run sibyl calibrate nfl --output audit.json         # NFL calibration audit, save for regime gate
uv run sibyl logs signals --limit 50                   # Recent signals from JSONL trade logs
uv run sibyl logs fills --since 2026-02-20             # Fills since date
uv run sibyl logs trace <trace_id>                     # Full lifecycle for a trace ID
uv run sibyl logs latency                              # Poll cycle latency percentiles
uv run sibyl logs query "SELECT * FROM logs WHERE ..."  # Raw DuckDB SQL on JSONL
uv run sibyl model list                   # List all registered models
uv run sibyl model list --domain crypto   # Filter by domain
uv run sibyl model show crypto_v6         # Full model details
uv run sibyl model compare crypto_v5 crypto_v6  # Side-by-side comparison
uv run sibyl model promote crypto_v6      # Promote to production
uv run sibyl model scan                   # Re-scan models directory
uv run sibyl research list                # List all ML research items
uv run sibyl research list --domain crypto # Filter by domain
uv run sibyl research list --phase p5      # Filter by priority phase (p1, p2, p3, p4, p5, p1_p4)
uv run sibyl research categories           # Category table with status counts
uv run sibyl research show venn-abers      # Full details + papers + code targets
uv run sibyl research roadmap              # Phase-grouped view with dependencies
uv run sibyl research status venn-abers evaluating  # Update status
uv run sibyl research benchmark venn-abers auc=0.901 brier=0.131  # Record results
uv run sibyl train mlb                    # Train MLB model
uv run sibyl train mlb --tune             # Train with hyperparameter grid search
uv run sibyl ingest mlb all --seasons 2024,2025,2026  # Ingest MLB data
uv run sibyl train nhl                    # Train NHL model
uv run sibyl train nhl --tune             # Train with hyperparameter grid search
uv run sibyl ingest nhl all --seasons 2024,2025,2026  # Ingest NHL data
uv run sibyl execution-report                           # Implementation shortfall summary + per-fill detail
uv run sibyl prices                                      # Price history tracker state
uv run sibyl run --config configs/paper_crypto_v6.toml --streaming  # WebSocket streaming mode
uv run sibyl run --config configs/paper_crypto_v6.toml --ppo-tuner  # Enable PPO RL parameter tuning
uv run sibyl train-ppo --log-dir logs/trading --output models/ppo_tuner.zip --timesteps 10000  # Offline PPO training
uv run sibyl allocate --total-bankroll 500000 --domains nfl,crypto,economics,mlb,nhl,weather  # Portfolio allocation
uv run sibyl allocate --entropy-views --output data/allocation.json  # Allocation with entropy pooling
uv run sibyl dashboard                                               # Launch OpsDashboard (port 8271)
uv run sibyl train equities                                          # Train equities model
uv run sibyl ingest equities all                                     # Ingest equities data
uv run sibyl markets scan --domain equities                          # Scan equities universe
uv run sibyl copy run --config configs/paper_copy_trader.toml  # Full orchestration
sibyl copy monitor                                                # Run Polymarket wallet monitor (writes IPC)
uv run sibyl copy run --config configs/paper_copy_trader.toml  # Full orchestration
sibyl copy monitor --top-n 500 --poll 60                          # Track top 500, poll every 60s
uv run sibyl copy leaders                                                # Show tracked leaders + stats
uv run sibyl copy signals                                                # Show current leader signals from IPC
uv run sibyl kol kol-monitor                                                 # Run KOL sentiment monitor (TwStalker scrape, 15min poll)
uv run sibyl kol kol-monitor --poll 300                                      # Custom poll interval (5min)
uv run sibyl kol kol-status                                                  # Show latest KOL signals from IPC
uv run sibyl version

# Paper trading scripts
uv run python scripts/paper_vrp.py                    # VRP paper trading (full trade lifecycle)
uv run python scripts/paper_vrp.py --once              # Single VRP evaluation
uv run python scripts/paper_vrp.py --reset --once      # Fresh start + single eval
uv run python scripts/paper_economics_live.py          # Economics live paper trading
uv run python scripts/paper_weather_fx.py              # Weather ForecastEx paper trading
uv run python scripts/paper_mm_kalshi.py               # Market making paper trader

# Monitoring
uv run python scripts/market_monitor.py                # Live market dashboard (Rich)
uv run python scripts/market_monitor.py --interval 30  # Faster refresh
uv run python scripts/edge_scanner_service.py          # Edge scanning (single-exchange)
uv run python scripts/edge_scanner_service.py --arb    # Cross-exchange arb scanning
```

## Package Management
```bash
# Install with all dev deps
uv pip install -e ".[dev]"

# Install with specific extras
uv pip install -e ".[nfl]"
uv pip install -e ".[claude]"
uv pip install -e ".[prefect]"   # Prefect workflow orchestration
uv pip install -e ".[duckdb]"    # DuckDB analytics layer
# mlflow: install separately (conflicts with pyarrow>=23)
pip install mlflow>=2.10
```

## Git
```bash
git status
git log --oneline -20
git diff
```

## OCaml Sibyl-DX
```bash
# Build + test (must be in ocaml/ dir with opam env)
cd ocaml && eval $(opam env) && dune build
dune test                                    # ~1126 tests across 82 suites
dune test --force                            # Force re-run (no cache)

# Paper trading
dune exec bin/main.exe -- paper --config configs/paper_delta_hedge.toml
dune exec bin/main.exe -- paper --config configs/paper_vol_arb.toml
dune exec bin/main.exe -- paper --config configs/paper_market_maker.toml

# Live trading (Deribit testnet/production)
dune exec bin/main.exe -- live --config configs/live_delta_hedge.toml

# Backtesting
dune exec bin/main.exe -- backtest -config configs/backtest_delta_hedge.toml

# View checkpoint
dune exec bin/main.exe -- status --checkpoint /tmp/sibyl-dx-checkpoint.json
```

## System Utils (Linux - Arch)
- `rg` (ripgrep) for content search
- `fd` for file finding
- `bat` for file viewing
- `eza` for directory listing
