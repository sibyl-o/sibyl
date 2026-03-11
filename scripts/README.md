# Scripts

Utility and diagnostic scripts for development, debugging, and Polymarket wallet operations. Not part of the main `sibyl` CLI -- these are standalone Python scripts run directly.

## Script Inventory

| Script | Purpose | Usage |
|--------|---------|-------|
| `diagnose_paper.py` | Trace why paper trading produces zero signals | `uv run python scripts/diagnose_paper.py` |
| `run_diag_trader.py` | Run paper trader for 3 cycles with DEBUG logging | `uv run python scripts/run_diag_trader.py` |
| `validate_dirichlet.py` | Validate Dirichlet stacking vs ML-only/BS-only baselines | `uv run python scripts/validate_dirichlet.py` |
| `setup_polymarket_creds.py` | Generate Polymarket API creds from Polygon wallet key | `python scripts/setup_polymarket_creds.py` |
| `test_polymarket_connection.py` | Validate Polymarket API credentials and connectivity | `uv run python scripts/test_polymarket_connection.py` |
| `return_funds_to_ledger.py` | Send USDC + POL from hot wallet back to Ledger | `uv run python scripts/return_funds_to_ledger.py` |
| `swap_usdc_to_usdce.py` | Swap native USDC to USDC.e via ParaSwap (Polymarket requires USDC.e) | `uv run python scripts/swap_usdc_to_usdce.py` |
| `compare_paper.py` | Compare paper trading results across model versions | `uv run python scripts/compare_paper.py` |
| `migrate_registry.py` | Migrate research registry from single JSON to per-category files | `uv run python scripts/migrate_registry.py` |
| `economics_edge_scan.py` | Live edge comparison: model prob vs Kalshi market price for economics contracts | `uv run python scripts/economics_edge_scan.py --min-edge 3` |
| `analyze_vrp_history.py` | Historical VRP analysis from local VIX+SPY parquets (regime patterns, signal frequency) | `uv run python scripts/analyze_vrp_history.py` |
| `paper_vrp.py` | VRP paper trading with full trade lifecycle (FIFO positions, mark-to-market, exits) | `uv run python scripts/paper_vrp.py` |
| `paper_economics_live.py` | Economics live paper trading (Kalshi contracts, FIFO fills, Rich display) | `uv run python scripts/paper_economics_live.py` |
| `paper_weather_fx.py` | Weather ForecastEx paper trading | `uv run python scripts/paper_weather_fx.py` |
| `paper_mm_kalshi.py` | Market making paper trader for Kalshi | `uv run python scripts/paper_mm_kalshi.py` |
| `paper_edge_harvester.py` | Edge harvester paper trading | `uv run python scripts/paper_edge_harvester.py` |
| `market_monitor.py` | Live Rich terminal dashboard (equities, crypto, bonds, fear gauges, commodities) | `uv run python scripts/market_monitor.py` |
| `edge_scanner_service.py` | Live edge scanning service (single-exchange + cross-exchange arb with `--arb`) | `uv run python scripts/edge_scanner_service.py --arb` |
| `ingest_insider_edgar.py` | SEC EDGAR insider filing ingestion for equities features | `uv run python scripts/ingest_insider_edgar.py` |
| `ingest_alpaca_prices.py` | Alpaca IEX price ingestion for equities (6yr history, free) | `uv run python scripts/ingest_alpaca_prices.py` |
| `ingest_equities.py` | Equities data ingestion (Polygon/FMP/SEC) | `uv run python scripts/ingest_equities.py` |
| `run_economics_backtest.py` | Economics backtest CLI (183 historical FOMC/CPI events) | `uv run python scripts/run_economics_backtest.py` |
| `batch_vol_surface.py` | Batch SVI vol surface fitting | `uv run python scripts/batch_vol_surface.py` |
| `analyze_crypto_near_money.py` | Near-money crypto contract analysis | `uv run python scripts/analyze_crypto_near_money.py` |

## Categories

### Diagnostics

Scripts for debugging the paper trading pipeline:

- **`diagnose_paper.py`** -- Simulates one prediction+pricing cycle end-to-end, printing what each component (data fetcher, price service, model, strategy) produces. Used to trace zero-signal bugs.

- **`run_diag_trader.py`** -- Runs the actual LiveTrader for 3 cycles with DEBUG logging enabled on key modules (directional strategy, price feed, paper client). Useful for seeing the full async flow.

- **`validate_dirichlet.py`** -- Runs CryptoBacktester comparing Dirichlet-combined predictions against ML-only and BS-only. Exits 0 if both Brier and Kelly ROI improve, 1 otherwise.

### Polymarket Wallet Operations

Scripts for managing the Polymarket hot wallet on Polygon:

- **`setup_polymarket_creds.py`** -- One-time setup. Prompts for your Polygon private key, derives CLOB API credentials (apiKey, secret, passphrase) via L1 auth, prints env vars for `.env`.

- **`test_polymarket_connection.py`** -- 5-stage connectivity test: env vars present, Gamma API (public), CLOB API (public orderbook), authenticated balance, authenticated positions.

- **`return_funds_to_ledger.py`** -- Sends all native USDC and remaining POL (minus gas) back to the Ledger Polygon address. Dry-run by default, `--execute` to send.

- **`swap_usdc_to_usdce.py`** -- Polymarket requires bridged USDC.e, not native USDC. Uses ParaSwap aggregator API (no API key) to find the best DEX route. Dry-run by default, `--execute` to swap. Optional `--amount` to swap partial balance.

### Paper Trading

Scripts for paper trading across different strategies:

- **`paper_vrp.py`** -- VRP (Variance Risk Premium) paper trading. Sells volatility when VRP is elevated. Full trade lifecycle: VIX-derived synthetic contract pricing, FIFO position tracking, Kalshi-style fees, profit take (50%) / stop loss (200%) exits, mark-to-market P&L. Uses yfinance live data with FRED parquet fallback. `--once` for single eval, `--reset` to start fresh.

- **`paper_economics_live.py`** -- Economics paper trading against live Kalshi contracts. Discovers real contracts via market scanner, computes model edge vs market mid, records trades with FIFO fills, updates unrealized P&L, Rich terminal display.

- **`paper_weather_fx.py`** -- Weather paper trading via ForecastEx/IBKR.

- **`paper_mm_kalshi.py`** -- Market making paper trader for Kalshi.

- **`paper_edge_harvester.py`** -- Edge harvester paper trading.

### Monitoring

- **`market_monitor.py`** -- Live Rich terminal dashboard for tmux pane. Tracks SPY, QQQ, IWM, VIX, Crude Oil, Gold, Defense ETF, DXY, BTC, ETH, TLT, 10Y Yield. Shows stress indicators (ELEVATED/PANIC VIX, OIL SPIKE) and inline VRP paper status. Polls yfinance every 60s. `--interval 30` for faster refresh.

- **`edge_scanner_service.py`** -- Continuous edge scanning. Single-exchange mode (default) or cross-exchange arb mode (`--arb`). Writes `contract_edges.json` + `arb_opportunities.json` for OCaml consumer.

### Data Ingestion

- **`ingest_insider_edgar.py`** -- SEC EDGAR Form 4 insider filing ingestion for equities feature extraction.

- **`ingest_alpaca_prices.py`** -- Alpaca IEX price history ingestion. 6yr free history, split+dividend adjusted.

- **`ingest_equities.py`** -- Multi-source equities data ingestion (Polygon, FMP, SEC).

### Safety

The wallet scripts (`return_funds_to_ledger.py`, `swap_usdc_to_usdce.py`) default to **dry-run mode** and require explicit `--execute` to perform transactions.
