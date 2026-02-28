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
- Six domains: NFL (`domains/nfl/`), Crypto (`domains/crypto/`), Economics (`domains/economics/`), MLB (`domains/mlb/`), NHL (`domains/nhl/`), Weather (`domains/weather/`)

### Exchange Abstraction
- `markets/` — ABCs (MarketClient, Order, Position)
- `exchanges/kalshi/` — Kalshi (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket (HMAC-SHA256 auth, CLOB client, schemas, websocket)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy**: Uses `math.erfc` for normal CDF
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **TOML config**: Cascade: `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env var
- **systemd ready**: LiveTrader has sd_notify watchdog, SIGTERM/SIGUSR1 signal handlers

## Stats (as of Weather Alpha session, 2026-02-28)
- 382 source files (339 Python + 19 R + 3 SQL + 1 Stan) + 26 deploy files
- 7558 unit tests + 83 integration tests (all passing)
- 6 domains: NFL, Crypto, Economics, MLB, NHL, Weather
- Research registry: 172 items (140 implemented, 31 proposed, 1 superseded) across 16 categories
- Crypto features: 159 (with 7 LLM signals, 4 logit diffusion, 3 eSSVI), DirichletStacker: up to 11 experts (ml, bs, options, tabpfn, tft, chronos_lite, patch_tst, mamba, itransformer, kan, bayesian)
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v11 (31 features from 129, 87.45% acc, 0.963 AUC)
- Experimental: Crypto v12 (32/129, 0.879 AUC, PBO 0.810), v13 (60/129, 0.883 AUC, 7-expert stacker), Weather v1 (bias-corrected GFS), Weather v2 pending retrain (42 features, 4-season bias, ensemble uncertainty)
- Portfolio: BlackLitterman allocator + HRP allocator (Lopez de Prado 2016)
- Market scanners: NFL, Crypto, Weather, MLB, NHL (all 5 Kalshi-traded domains covered)
- Deploy: 14 systemd units, post-receive hook, 3 bootstraps
- Execution: HawkesEstimator, ExecutionMLSelector, ExecutionTimingAnalyzer, MakerTakerOptimizer, FillProbabilityModel (7 features) — all wired into LiveTrader via opt-in config (X1 session)
- Monitoring: ExecutionQualityTrigger (edge capture ratio retrain signal) — wired to SettlementBus via config
- Shared: LogitDiffusionCalibrator (jump-diffusion pricing for prediction markets) — 4 features wired into crypto extractor
- Config: 6 new execution config dataclasses (DXBridgeConfig, ExecutionQualityConfig, HawkesConfig, ExecutionTimingConfig, MakerTakerConfig, ExecutionMLConfig) in schema.py, all opt-in (enabled: false)

## OCaml Sibyl-DX (Derivatives Engine)
- Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`)
- OCaml handles: Black-Scholes pricing, Greeks, delta hedge, vol arb, market maker (A-S), execution (A-C/TWAP/VWAP)
- Python handles: ML signals, domain logic, model training
- 65 lib files (10,888 LOC), 59 test files (13,230 LOC), 765 tests across 59 suites
- Phase 16 (DX16) complete: vol_regime + vol_arb IPC feedback loop closed (OCaml writes → Python reads). write_vol_regime/write_vol_arb in bridge.ml, vol_arb_summary accessor on strategy interface, trader loop IPC exports.
- Phase 15 complete: signal consumer, reconciliation, live command (Deribit testnet/prod), graceful shutdown wiring, preflight smoke test, margin gate, partial fills
- OCaml risk hierarchy: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate → Execute
- Strategies: delta hedge, vol arb (SVI fitter), market maker (Avellaneda-Stoikov)
- Exchange: Deribit REST+WS+HMAC, Paper, Backtest (timeline-based)
- Build: `cd ocaml && eval $(opam env) && dune build && dune test`