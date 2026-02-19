# Sibyl — Project Overview

## Purpose
Sibyl is a **domain-agnostic prediction market trading system**. It supports any binary contract market (NFL, crypto, politics, weather) through a domain plugin architecture. Currently targets Kalshi and Polymarket.

## Architecture
```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System
- `DomainPlugin` ABC → `PredictionModel` + `ContractParser`
- Contracts routed via `ContractParser.can_handle()`
- Two domains: NFL (`domains/nfl/`) and Crypto (`domains/crypto/`)

### Exchange Abstraction
- `markets/` — ABCs (MarketClient, Order, Position)
- `exchanges/kalshi/` — Kalshi (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket (HMAC-SHA256 auth, CLOB client, schemas, websocket)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy**: Uses `math.erfc` for normal CDF
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **6 core deps only**: httpx, websockets, cryptography, typer, rich, tomli
- **TOML config**: Cascade: `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env var
- **systemd ready**: LiveTrader has sd_notify watchdog, SIGTERM/SIGUSR1 signal handlers
- **DB creds from .env**: `_load_dotenv()` reads project-root `.env` file, env vars override

## Module Map
| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC, Order, Position, OrderBook, paper client |
| `src/sibyl/trading/` | Strategies (directional, market maker, hybrid, arbitrage, stat arb) |
| `src/sibyl/risk/` | Kill switch, drawdown, position limits, feature health, risk manager |
| `src/sibyl/execution/` | Trade executor, live trader, reconciliation, price feed |
| `src/sibyl/monitoring/` | PnL tracker, trade logger (signal metadata, settlement events), alert manager, calibration, performance report (per-asset/daily/calibration/risk) |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor |
| `src/sibyl/exchanges/kalshi/` | Kalshi auth, client, schemas, websocket |
| `src/sibyl/exchanges/polymarket/` | Polymarket auth, CLOB client, schemas, websocket |
| `src/sibyl/domains/` | Domain plugin ABCs and registry |
| `src/sibyl/domains/nfl/` | NFL domain plugin (features, model, parser, ingestion, trainer) |
| `src/sibyl/domains/nfl/futures/` | Futures model: Elo ratings, Monte Carlo simulator, NFLFuturesModel |
| `src/sibyl/domains/nfl/market_scanner.py` | Kalshi NFL market discovery (scans 7 series tickers) |
| `src/sibyl/domains/nfl/backtest.py` | Walk-forward backtesting with Kelly ROI and calibration |
| `src/sibyl/domains/crypto/` | Crypto domain: plugin, parser, BS+ML models, features, trainer, backtest, contract generator |
| `src/sibyl/domains/crypto/data/` | Crypto data pipeline: OHLCV fetcher, derivatives/IV/macro fetchers, parquet store, price service |
| `src/sibyl/domains/crypto/features/` | 53-feature extractor: core 28 (momentum, volatility, volume, regime, calendar) + 13 Tier 1 (VRP, event calendar, cross-asset, S/R, contrarian) + 12 supplementary (derivatives, IV, macro, Fear & Greed opt-in) |
| `src/sibyl/config/` | TOML config loader, schema (incl. TraderConfig) |
| `src/sibyl/cli/` | Typer CLI entry point, component factory, `sibyl markets` command |
| `src/sibyl/monitoring/report.py` | Performance reporting: checkpoint + trade log → summary stats |
| `src/sibyl/integrations/` | Optional integrations: MLflow tracking, DuckDB analytics, Prefect workflows |
| `deploy/` | Production deploy: systemd units, post-receive hook, bootstraps (full + crypto-only), PG tuning |

## Database (NFL Domain)
- PostgreSQL on localhost:5544, database `devdb01`
- 19 tables + 1 view: games, plays, nextgen_*, espn_qbr, injuries, team_injury_load, coaching_staff, rosters_weekly (+rosters view), odds_history, semantic_news, snap_counts, pfr_passing, pfr_defense, combine, depth_charts, ftn_charting, participation, players, draft_picks, officials
- `rosters` is a VIEW aliasing `gsis_id` → `player_id` (for NextGen stats JOINs)
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int)

## Crypto Domain
- Parquet-backed data store (BTC, ETH daily OHLCV from Binance US)
- **Training pipeline (session 26)**: Early stopping (`early_stopping_rounds=15` XGBoost param), feature importance pruning (`min_feature_importance` threshold on `feature_importances_`), temporal CV grid search (`_tune_hyperparams()` over max_depth/gamma/min_child_weight), F&G features opt-in only via `include_fear_greed=False` default (prevents noisy daily signal regression)
- CryptoPriceService provides rolling OHLCV cache for live/paper trading (interval-aware: 1h for paper, 1d default)
- `price_interval` TOML config wired in factory.py; cooldown scales with interval (1h→60s, 1d→300s)
- PaperPriceFeed derives contract prices from BS using real spot data
- Model: Black-Scholes baseline (live IV) + XGBoost ML (Crypto v3: 51 features, Platt calibration, 79.9% acc, 0.885 AUC)
- Spot price synced from plugin context → model (no hardcoded defaults in live use)
- Alpha data: derivatives (OKX/Bybit), implied vol (Deribit), macro (FRED API)
- Exit signals: strategy generates closing signals when edge reverses on held positions
- Contract auto-rotation: `generate_paper_contracts()` creates fresh tickers from spot prices (factory wires closure-based refresher)
- PnL checkpointing: JSON save/load for crash recovery (atomic write, saved on fill/shutdown/periodic)
- Zero-signal alerts: consecutive empty cycle counter with configurable warning threshold
- Shutdown: `stop()` cancels in-flight orders before task cancellation
- Position retention: checkpoint positions merged into contract list on restore + refresh (prevents orphaned positions)
- Auto-settlement: `_contract_settler` callback settles expired contracts at intrinsic value (side-aware, FIFO avg entry)

## Stats (Sessions 1-26)
- 119 source files (111 Python + 7 R + 1 SQL) + 20 deploy files
- ~31K LOC src, ~26K LOC tests
- 1554 unit tests + 58 integration tests (all passing)
- ruff: 0 errors
- 2 domains: NFL (19 tables + 1 view, XGBoost), Crypto (BS + XGBoost + Platt, parquet)
- Trained models: NFL v3 (418 features, 62.9% win acc, 0.691 AUC), Crypto v3 (51 features, 79.9% acc, 0.885 AUC)
- Correlation-aware Kelly sizing, FIFO mark-to-market P&L, signal immutability
- Production deploy infra: 8 systemd units, post-receive hook, bootstraps (full + crypto-only), PG tuning
- Crypto deploy: service decoupled from PG, config.paper-crypto.toml, bootstrap-crypto.sh (no PG/R/NFL)
- Console output: BUY YES/NO labels, fills/positions in header, contextual no-signal messages
- Production hardening: contract auto-rotation, PnL checkpointing, zero-signal alerts, shutdown order cancel
- 24/7 readiness: position retention on contract refresh, auto-settlement of expired contracts
- Observability (session 23): signal metadata in JSONL, settlement-outcome pairing, calibration analysis (ECE), per-asset/daily P&L, data freshness warnings
- **Integrations (session 26)**: `SibylMLflowTracker` in `integrations/mlflow_tracking.py` (experiment tracking, install mlflow separately — conflicts with pyarrow>=23), `DuckDBQueryEngine` in `integrations/duckdb_store.py` (parquet analytics with predicate pushdown, SQL LEAD() batch labels), Prefect flows in `integrations/prefect_flows.py` (3 flows: crypto-data, crypto-train, crypto-daily), optional deps: `sibyl[prefect]`, `sibyl[duckdb]`