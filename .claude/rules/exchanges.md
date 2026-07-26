---
paths:
  - "src/sibyl/exchanges/**"
  - "src/sibyl/markets/**"
---

# Exchange Integration

## Architecture
`MarketClient` ABC in `src/sibyl/markets/` defines the interface. Each exchange implements it.

## Exchange Implementations
| Exchange | Auth | Module |
|----------|------|--------|
| Kalshi | RSA-PSS (`KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY`) | `exchanges/kalshi/` |
| Polymarket | HMAC-SHA256 (`POLYMARKET_API_KEY/SECRET/PASSPHRASE/ADDRESS`) | `exchanges/polymarket/` |
| Alpaca | API key (`ALPACA_API_KEY`, `ALPACA_SECRET_KEY`) | `exchanges/alpaca/` |
| Kraken | HMAC-SHA512 nonce (`KRAKEN_API_KEY`, `KRAKEN_API_SECRET`) | `exchanges/kraken/` |
| IBKR | Socket to IB Gateway (localhost:4001/4002) | `exchanges/ibkr/` |
| Public.com | Bearer token via SDK (`PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`) | `exchanges/public/` |
| Tradier | Bearer access token (`TRADIER_ACCESS_TOKEN`, `TRADIER_ACCOUNT_ID`, `TRADIER_SANDBOX`) | `exchanges/tradier/` |
| Ironbeam | Username+API-key → Bearer token (`IRONBEAM_USERNAME`, `IRONBEAM_API_KEY`, `IRONBEAM_ACCOUNT_ID`, `IRONBEAM_LIVE`) | `exchanges/ironbeam/` |
| Bybit | HMAC (`BYBIT_API_KEY`, `BYBIT_API_SECRET`, `BYBIT_TESTNET`) — standalone, NOT a `MarketClient` subclass | `exchanges/bybit/` |
| Paper | No auth (exchange-agnostic) | `markets/paper_client.py` |

## Key Patterns
- All prices in cents (1-99 = 1-99% implied probability)
- Auth classes use `from_env()` factory pattern
- REST clients use `httpx.AsyncClient` (Public.com wraps official SDK instead)
- WebSocket clients use `websockets` library
- Rate limiting is per-exchange (Kraken: public/private split)
- Paper client wraps any real client for simulation

## Adding an Exchange
1. Create `src/sibyl/exchanges/<name>/`
2. Implement `<Name>Client(MarketClient)` with required methods
3. Implement `<Name>Auth` with `from_env()` and signing logic
4. Add schemas in `schemas.py`
5. Add to `cli/factory.py` exchange selection
