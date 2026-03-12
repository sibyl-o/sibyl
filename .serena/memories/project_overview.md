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
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy**: Uses `math.erfc` for normal CDF
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **TOML config**: Cascade: `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env var
- **systemd ready**: LiveTrader has sd_notify watchdog, SIGTERM/SIGUSR1 signal handlers

## Stats (as of 2026-03-11)
- 564 source files (516 Python + 39 R + 4 SQL + 5 Stan) + 87 OCaml lib + 39 deploy files
- 11001 unit tests + 205 integration tests (all passing)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- Research registry: 193 items (171 implemented, 21 proposed, 1 superseded) across 17 categories
- Crypto features: 170 (with 12 LLM signals, 4 logit diffusion, 3 eSSVI, 6 cross-domain econ), DirichletStacker: up to 11 experts (ml, bs, options, tabpfn, tft, chronos_lite, patch_tst, mamba, itransformer, kan, bayesian)
- Crypto trainer: 3 target modes (outcome/edge_residual/edge_class), consensus feature selector (--consensus), NaN pre-filter (--nan-filter)
- Learning: ConsensusFeatureSelector (10-model rank-based voting), VolPercentileRegime (deterministic P33/P67 HMM fallback)
- Economics features: 57 (12 groups, FRED + FMP + cross-domain)
- Equities features: 123 (technical + fundamental + LLM-derived + insider + macro + cross-domain)
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken (new), IBKR/ForecastEx (new)
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v11 (31 features from 129, 87.45% acc, 0.963 AUC), Economics Bayesian v3 (15 features, Rhat 1.004, ESS 1757)
- MLB v3 code ready (151 features, 12 sub-extractors, inference pipeline wired, needs training)
- Experimental: Crypto v12 (32/129, 0.879 AUC, PBO 0.810), v13 (60/129, 0.883 AUC, 7-expert stacker), v14 (32/82, 0.941 AUC, PBO 0.000, edge_residual mode, 5 ensemble + 3 DL experts), Weather v2 (42 features, 4-season bias, ensemble uncertainty)
- Portfolio: PortfolioOrchestrator (HRP + EntropyPooling + CorrelationRegime → allocation.json), BlackLitterman allocator, `sibyl allocate` CLI
- Claude-in-the-loop: ClaudeTradeReviewer (SettlementBus), ClaudeTradingOverseer, ClaudeBriefingGenerator
- OpsDashboard: FastAPI web UI (port 8271), 15 API endpoints (incl. execution-quality, processes, supervisor, data-freshness, settlements), systemd user service on dev machine
- Market scanners: NFL, Crypto, Weather, MLB, NHL, Equities (6 domains with scan support; equities scans local data store)
- Deploy: 20 systemd units (15 services + 5 timers), post-receive hook, 3 bootstraps
- Cross-domain: MacroDataProvider (shared FRED reader), CrossDomainSignalProvider (bidirectional econ↔equities), FMPMacroFetcher
- Execution: HawkesEstimator, ExecutionMLSelector, ExecutionTimingAnalyzer, MakerTakerOptimizer, FillProbabilityModel (7 features) — all wired into LiveTrader via opt-in config (X1 session)
- Monitoring: ExecutionQualityTrigger (edge capture ratio retrain signal) — wired to SettlementBus via config
- Shared: LogitDiffusionCalibrator (jump-diffusion pricing for prediction markets) — 4 features wired into crypto extractor
- Config: 6 new execution config dataclasses (DXBridgeConfig, ExecutionQualityConfig, HawkesConfig, ExecutionTimingConfig, MakerTakerConfig, ExecutionMLConfig) in schema.py, all opt-in (enabled: false)

## OCaml Sibyl-DX (Derivatives Engine)
- Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`)
- OCaml handles: Black-Scholes pricing, Greeks, delta hedge, vol arb, market maker (A-S), execution (A-C/TWAP/VWAP)
- Python handles: ML signals, domain logic, model training
- 87 lib files, 80 test files, ~1085 tests across 78 suites
- DX-Alpaca: Alpaca exchange client (OCC parser, auth, REST, EXCHANGE impl), portfolio multiplier fix, config dispatch, paper-alpaca CLI
- Phase 20 (DX20) complete: Deep hedging (Bühler et al. 2019, NN inference engine, analytical fallback)
- Phase 19: Rough Heston (El Euch & Rosenbaum 2019, fractional Riccati, Adams predictor-corrector)
- Phase 18: Heston (1993, Lewis Fourier pricing, Gauss-Laguerre quadrature, Nelder-Mead calibration)
- Phase 17: SABR (Hagan 2002), monitoring library (ring-buffer histograms, cycle timing)
- Phase 16: vol_regime + vol_arb IPC feedback loop closed
- Phase 15: signal consumer, reconciliation, live command, graceful shutdown, margin gate, partial fills
- OCaml risk hierarchy: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate → Execute
- Strategies: delta hedge, deep hedger (Bühler et al. 2019, NN policy + analytical fallback), vol arb (SVI/SABR/Heston/Rough Heston), market maker (Avellaneda-Stoikov)
- Exchange: Deribit REST+WS+HMAC, Alpaca REST (OCC options + equity, paper/live), Kalshi REST (RSA-PSS auth), Polymarket CLOB REST (HMAC-SHA256 auth), Paper, Backtest (timeline-based)
- Edge pipeline: Python `edge_scanner_service.py --arb` → contract_edges.json + arb_opportunities.json → OCaml reads + executes
- Build: `cd ocaml && eval $(opam env) && dune build && dune test`

## Supervisor Module (`src/sibyl/supervisor/`)
- Autonomous paper trading oversight: Watcher (5-min scan), Retrainer (subprocess train → validate → deploy), Analyst (daily Claude Haiku diagnosis)
- InterventionTracker for meta-learning from supervisor actions