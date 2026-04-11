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

## Stats (as of 2026-03-19)
- 633 Python source files + 39 R + 4 SQL + 5 Stan + 87 OCaml lib + 40 deploy files
- ~203K LOC src, ~213K LOC tests
- 14972 unit tests + 220 integration tests (all passing)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- Research registry: 296 items across 20 categories (295 implemented, 0 proposed, 1 superseded) — 100% complete
- Crypto features: 203 (83 base + 120 supplementary incl. 6 KOL signals), DirichletStacker: up to 12 experts (ml, bs, options, tabpfn, tft, chronos_lite, patch_tst, mamba, itransformer, kan, wavenet, bayesian)
- Crypto trainer: 3 target modes (outcome/edge_residual/edge_class), consensus feature selector (--consensus), NaN pre-filter (--nan-filter)
- Learning: ConsensusFeatureSelector, VolPercentileRegime, ActiveLearner, EnsembleDistiller, AttentionFeatureSelector, TemporalContrastiveEncoder, TransformerExpert, MultiTaskLearner, KANHybridModel, TabNetModel, DiscreteTokenizer
- Economics features: 65 (12 groups + 8 KOL-thesis stress, 22 FRED series + FMP + cross-domain)
- Equities features: 254 (technical + fundamental + LLM-derived + insider + macro + cross-domain + financial scores + 6 KOL signals)
- Research scout: 35 sources, 6 types (arxiv, reddit, web, github, hackernews, twitter)
- TwitterKOLMonitor: TwStalker scrape → NLP → regime shift → IPC signals, CLI `sibyl kol`
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken (new), IBKR/ForecastEx (new), Public.com (primary brokerage, SDK-wrapped)
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v11 (31 features from 129, 87.45% acc, 0.963 AUC), Economics Bayesian v3 (15 features, Rhat 1.004, ESS 1757)
- MLB v3 code ready (151 features, 12 sub-extractors, inference pipeline wired, needs training)
- Experimental: Crypto v12-v14, Weather v2, Equities v7a_short, Sector ETF v1
- Portfolio: PortfolioOrchestrator (HRP + EntropyPooling + CorrelationRegime → allocation.json), BlackLitterman allocator, `sibyl allocate` CLI
- Claude-in-the-loop: ClaudeTradeReviewer (SettlementBus), ClaudeTradingOverseer, ClaudeBriefingGenerator
- OpsDashboard: FastAPI web UI (port 8271), 15 API endpoints, systemd user service
- Deploy: 28 systemd units (21 services + 7 timers), post-receive hook, 3 bootstraps

## Paper Trading (NucBox K11)
- Host: sibyl@192.168.1.5, Debian 13, Ryzen 9 8945HS, 58GB RAM
- Infrastructure: Docker + TimescaleDB PG16 (32 tables), R 4.5, uv, Python 3.13
- All 17 API keys deployed to /etc/sibyl/env
- 7 strategies in tmux `paper` session: Crypto v11, Copy Trader, NHL, Weather, MLB, Economics, VRP
- Health check: /tmp/health_check.py (31/31 green)
- Key fix: paper client prices synced from real Kalshi orderbook (not BS-implied) via set_price() in LiveTrader

## OCaml Sibyl-DX (Derivatives Engine)
- Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`)
- OCaml handles: Black-Scholes pricing, Greeks, delta hedge, vol arb, market maker (A-S), execution (A-C/TWAP/VWAP)
- Python handles: ML signals, domain logic, model training
- 87 lib files, 82 test files, ~1126 tests across 82 suites
- Strategies: delta hedge, deep hedger (Bühler et al. 2019), vol arb (SVI/SABR/Heston/Rough Heston), market maker (Avellaneda-Stoikov), edge harvester (IPC-fed contract edges), arb executor (cross-exchange), copy trader (Polymarket wallet mimicry via IPC leader signals)
- Exchange: Deribit REST+WS+HMAC, Alpaca REST (OCC options + equity), Kalshi REST (RSA-PSS), Polymarket CLOB REST (HMAC-SHA256), Paper, Backtest
- Edge pipeline: Python `edge_scanner_service.py --arb` → contract_edges.json + arb_opportunities.json → OCaml reads + executes
- Copy trader pipeline: Python `polymarket_wallet_monitor.py` → leader_signals.json → OCaml copy_trader reads + executes
- Build: `cd ocaml && eval $(opam env) && dune build && dune test`

## Supervisor Module (`src/sibyl/supervisor/`)
- Autonomous paper trading oversight: Watcher (5-min scan), Retrainer (subprocess train → validate → deploy), Analyst (daily Claude Haiku diagnosis)
- InterventionTracker for meta-learning from supervisor actions