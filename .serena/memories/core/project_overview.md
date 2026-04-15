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
- Seven domains: NFL (`domains/nfl/`), Crypto (`domains/crypto/`), Economics (`domains/economics/`), MLB (`domains/mlb/`), NHL (`domains/nhl/`), Weather (`domains/weather/`), Equities (`domains/equities/`)

### Exchange Abstraction
- `markets/` — ABCs (MarketClient, Order, Position)
- `exchanges/kalshi/` — Kalshi (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket (HMAC-SHA256 auth, CLOB client, schemas, websocket)
- `exchanges/alpaca/` — Alpaca (API key auth, fractional shares, paper/live mode, options chain/snapshot/order)
- `exchanges/kraken/` — Kraken (HMAC-SHA512 nonce auth, REST client, public/private rate limiting)
- `exchanges/ibkr/` — IBKR TWS (socket auth to IB Gateway, equities/CME futures/ForecastEx, BUY-only exit conversion)
- `exchanges/public/` — Public.com (SDK-wrapped Bearer token auth, equities/options/crypto/ETF/bonds, commission-free, price streaming, strategy preflight)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy**: Uses `math.erfc` for normal CDF
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **TOML config**: Cascade: `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env var
- **systemd ready**: LiveTrader has sd_notify watchdog, SIGTERM/SIGUSR1 signal handlers

## Stats (as of 2026-04-15)
- 713 Python source files + 39 R + 5 SQL + 5 Stan + 174 OCaml (lib+test) + 37 deploy units
- ~227K LOC src, ~226K LOC tests
- ~15,732 unit tests + 292 integration tests (all passing)
- 6 exchanges: Kalshi (live), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR, Public.com (primary brokerage)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v16b (53 features, 84.49% acc, 0.934 AUC), Economics Bayesian v3 (15 features, Rhat 1.004)
- Equities v7 PRODUCTION (97 features, IC=0.139, IR=1.056, LambdaRank 252d)
- Equities v8c CANDIDATE (102 features, IC=0.112, IR=1.106, residualized target, PBO=0.0)
- Equities paper trading live: 18 market orders via Alpaca ($500 each), full feature pipeline + ValuePortfolioBuilder
- Research registry: 407 items across 22 categories (341 implemented, 65 proposed, 1 superseded)
- Deploy: 37 systemd units (27 services + 10 timers), post-receive hook, 3 bootstraps
- Full codebase audit (2026-04-05 to 2026-04-10): 410 bugs found and fixed across 46 commits
- v8 alpha push (2026-04-12 to 2026-04-13): 17 alpha levers, 6 ablation experiments, recession detector, alpha orthogonalizer, GP rebalancer, PEAD strategy, cost-aware crypto training
- MCP servers: public (brokerage, 16 tools), expert-panel (Gemini/OpenAI), firecrawl, finnhub, alphavantage, massive
- OCaml sibyl-dx: pricing/Greeks/vol arb/market making, Deribit+Alpaca+Kalshi+Polymarket exchanges
- Non-indexed languages (no LSP — use `read_file` directly):
  - **SQL** (5 files): `docker/04-system.sql`, `domains/nfl/ingestion/schema.sql`, `domains/nhl/schema.sql`, `domains/mlb/schema.sql`, `domains/mlb/ingestion/schema_boxscores.sql`
  - **Stan** (5 files): `domains/economics/bayesian/regime_switching.stan`, `domains/economics/bayesian/single_regime_distributional.stan`, `domains/economics/bayesian/regime_switching_distributional.stan`, `domains/equities/bayesian/equities_sector_regime.stan`, `domains/mlb/bayesian/mlb_hierarchical.stan`
  - **Proto** (1 file): `src/sibyl/serving/proto/sibyl_serving.proto` (gRPC model serving definition)