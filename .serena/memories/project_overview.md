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

## Stats (as of v11 training, 2026-02-26)
- 302 source files (292 Python + 7 R + 3 SQL) + 26 deploy files
- 6662 unit tests + 50 integration tests (all passing)
- 6 domains: NFL, Crypto, Economics, MLB, NHL, Weather
- Research registry: 144 items (112 implemented, 31 proposed, 1 superseded) across 16 categories
- Production models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), Crypto v6 (36 features, 80.78% acc, 0.893 AUC)
- Experimental: Crypto v7-v11 (v11: 32/118 features, 0.883 AUC, PBO 0.867, +ChronosLite +NeuralRegime +HMM)
- Deploy: 14 systemd units, post-receive hook, 3 bootstraps