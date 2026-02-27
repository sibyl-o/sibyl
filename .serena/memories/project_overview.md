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

## Stats (as of P1 session, 2026-02-26)
- 312 source files (302 Python + 7 R + 3 SQL) + 26 deploy files
- 6782 unit tests + 50 integration tests (all passing)
- 6 domains: NFL, Crypto, Economics, MLB, NHL, Weather
- Research registry: 144 items (116 implemented, 27 proposed, 1 superseded) across 16 categories
- Crypto features: 129 (with 7 LLM signal features), DirichletStacker: up to 9 experts
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v9 (51 features, 77.47% acc, 0.879 AUC)
- Experimental: Crypto v6-v8/v10, Crypto v11 (31/129 features, 87.45% acc, 0.963 AUC, PBO 0.838, +ChronosLite +NeuralRegime +HMM +liquidity +LLM signals)
- Deploy: 14 systemd units, post-receive hook, 3 bootstraps