# CLAUDE.md — Sibyl: Prediction Market Trading System

## Overview

Sibyl is a domain-agnostic prediction market trading system. It started as a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market (NFL, crypto, politics, weather).

## Architecture

```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System

Domains (NFL, crypto, politics) register as plugins. The core system routes contracts to the correct domain via `ContractParser.can_handle()`:

```
Contract ID → DomainRegistry → ContractParser.can_handle() → DomainPlugin
                                                                  ↓
                                                          PredictionModel.predict()
```

### Exchange Abstraction

- `markets/` — ABCs (`MarketClient`, `Order`, `Position`, etc.)
- `exchanges/kalshi/` — Kalshi implementation (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket implementation (HMAC-SHA256 auth, CLOB REST client, schemas, websocket)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Module Map

| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC, Order, Position, OrderBook, paper client |
| `src/sibyl/trading/` | Strategies (directional, market maker, hybrid, arbitrage, stat arb) |
| `src/sibyl/risk/` | Kill switch, drawdown, position limits, feature health, risk manager |
| `src/sibyl/execution/` | Trade executor, live trader, reconciliation |
| `src/sibyl/monitoring/` | PnL tracker, trade logger, alert manager, calibration |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor |
| `src/sibyl/exchanges/kalshi/` | Kalshi auth, client, schemas, websocket |
| `src/sibyl/exchanges/polymarket/` | Polymarket auth, CLOB client, schemas, websocket |
| `src/sibyl/domains/` | Domain plugin ABCs and registry |
| `src/sibyl/domains/nfl/` | NFL domain plugin (first implementation) |
| `src/sibyl/config/` | TOML config loader and schema |
| `src/sibyl/cli/` | Typer CLI entry point |

## Key Classes

- `TradingStrategy` (ABC) → `DirectionalStrategy`, `MarketMaker`, `HybridStrategy`, `ArbitrageStrategy`, `StatArbStrategy`
- `MarketClient` (ABC) → `KalshiClient`, `PolymarketClient` (live), `PaperMarketClient` (sim)
- `RiskManager.check_signal()` — gates ALL signals through risk hierarchy
- `LiveTrader.run()` — main async orchestration loop
- `DomainPlugin` (ABC) → `NFLDomainPlugin`
- `PredictionModel` (ABC) — domain-specific model interface
- `ContractParser` (ABC) — maps contract IDs to domains

## Prices

All monetary values in **cents** (1-99 = 1-99% implied probability). No floats for money.

## Test Commands

```bash
# All tests
uv run pytest tests/ -o "addopts=" -q

# Specific module
uv run pytest tests/unit/risk/ -o "addopts=" -q
uv run pytest tests/unit/trading/ -o "addopts=" -q
```

## Exchange Auth

### Kalshi
Environment variables: `KALSHI_USER_ID`, `KALSHI_API_KEY`, `KALSHI_PRIVATE_KEY_PATH`
Fallback: `~/.kalshi/private_key.pem` (RSA-PSS)

### Polymarket
Environment variables: `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_PASSPHRASE`, `POLYMARKET_ADDRESS`
Auth: HMAC-SHA256 (base64url-encoded secret)

## Domain Plugin Development

To add a new domain (e.g., crypto):

1. Create `src/sibyl/domains/crypto/`
2. Implement `CryptoDomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `CryptoContractParser(ContractParser)` in `parser.py`
4. Implement `CryptoPredictionModel(PredictionModel)` in `model.py`
5. Register in `__init__.py`
6. Add tests in `tests/unit/domains/crypto/`

## Git Commit Style

Simple commit messages. NEVER add Co-Authored-By or AI attribution headers.

## Dependencies

Core: httpx, websockets, cryptography, typer, rich, tomli
ML/Data: xgboost, pandas, numpy, scikit-learn
Optional: anthropic (Claude signal validator), pytest/ruff/mypy (dev)

## Stats (Phase 2 + Session 1)

- 74 source files, ~19K LOC src, ~15K LOC tests
- 950 unit tests passing, 18 integration tests (skipped without devdb01)
