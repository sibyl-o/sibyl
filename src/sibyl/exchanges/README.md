# Exchanges

Live exchange implementations for the `MarketClient` ABC. Supported: **Kalshi** (US-regulated, RSA-PSS auth), **Polymarket** (CLOB, HMAC-SHA256 auth), **Alpaca** (US equities + options, API key auth), **Kraken** (crypto spot, HMAC-SHA512 nonce auth), **IBKR** (equities/CME futures/ForecastEx, TWS Gateway socket auth), **Public.com** (equities/options/crypto/ETF/bonds, SDK-wrapped Bearer token auth, commission-free), and **Tradier** (US equities + options, Bearer access-token auth, sandbox/live). Kalshi and Polymarket each provide REST client, WebSocket client, auth module, and schema converters. Alpaca, Kraken, and IBKR provide REST/socket clients, auth modules, and schemas. Public.com wraps the official `publicdotcom-py` SDK for auth, retry, and streaming.

## Architecture

```
  MarketClient ABC (markets/base.py)
  │
  ├── exchanges/kalshi/
  │   ├── KalshiAuth         RSA-PSS signing (3 headers)
  │   ├── KalshiClient       REST client → MarketClient
  │   ├── KalshiWebSocket    Streaming (ticker, orderbook, fills)
  │   └── schemas            Kalshi JSON ↔ internal dataclasses
  │
  ├── exchanges/polymarket/
  │   ├── PolymarketAuth     HMAC-SHA256 signing (5 headers)
  │   ├── PolymarketClient   REST client → MarketClient (3 API endpoints)
  │   ├── PolymarketWebSocket Streaming (market, book, trades)
  │   └── schemas            Polymarket JSON ↔ internal dataclasses
  │
  ├── exchanges/alpaca/
  │   ├── AlpacaAuth         API key auth (2 headers)
  │   ├── AlpacaClient       REST client → MarketClient (spot + options)
  │   └── schemas            Alpaca JSON ↔ internal dataclasses (incl. options)
  │
  ├── exchanges/kraken/
  │   ├── KrakenAuth         HMAC-SHA512 nonce-based signing
  │   ├── KrakenClient       REST client → MarketClient (spot trading)
  │   └── schemas            Kraken JSON ↔ internal dataclasses
  │
  ├── exchanges/ibkr/
  │   ├── IBKRAuth           Gateway socket auth (host/port/client_id)
  │   ├── IBKRClient         TWS Gateway → MarketClient (equities/futures/ForecastEx)
  │   └── schemas            IBKR ↔ internal dataclasses (BUY-only exit, APY)
  │
  └── exchanges/public/
      ├── PublicAuth         Bearer token via SDK (api_secret + account_id)
      ├── PublicClient       SDK wrapper → MarketClient (equities/options/crypto/ETF/bonds)
      └── schemas            SDK Pydantic models → internal dataclasses (Decimal→cents)
```

Schemas are the **only** modules that understand exchange-specific JSON. All other code works with generic dataclasses from `markets/base.py`.

## Component Table

### kalshi/

| File | Key Classes | Purpose |
|------|-------------|---------|
| `auth.py` | `KalshiAuth` | RSA-PSS signing (SHA-256, salt=DIGEST_LENGTH); `from_env()`, `from_key_file()`, `sign()`, `sign_websocket()` |
| `client.py` | `KalshiClient`, `KalshiClientConfig` | REST client: rate-limited (token bucket), retried (exp backoff), paginated; batch orders (20/req), batch cancel, market discovery (`get_events`, `get_markets`) |
| `schemas.py` | `parse_order`, `parse_fill`, `parse_position`, `parse_orderbook`, `parse_market_data`, `parse_contract`, `build_create_order_body`, `dollars_to_cents`, `KalshiPayloadError` | Bidirectional Kalshi JSON conversion against the venue's fixed-point fields (#2473: the integer cents/count fields were removed 2026-03-12): `*_dollars` -> cents by Decimal, ROUND_HALF_UP (fees round up; order-book levels round conservatively, a YES bid down and a YES ask up, after the complement); `*_fp` counts floor for market-wide data and must be whole for our own orders/fills/positions; `orderbook_fp` levels sorted by price; side from `outcome_side`/`book_side`. A payload missing a required field raises `KalshiPayloadError`, never defaults. `parse_market_listing`'s three PRICE fields keep the legacy `int(float(x)*100)` (`legacy_listing_price_cents`) through weather v3 look-1 (PR-1b) |
| `websocket.py` | `KalshiWebSocket`, `LocalOrderBook` | Real-time streaming: ticker, orderbook (snapshot `yes_dollars_fp`/`no_dollars_fp` + seq-numbered `price_dollars`/`delta_fp` deltas with gap detection; exact Decimal counts; `use_yes_price` pinned on subscribe via `USE_YES_PRICE`), fill notifications; an unreadable frame drops that ticker's book and requests a fresh snapshot (`update_subscription get_snapshot`); consumer callbacks run outside the frame catch; auto-reconnect (configurable attempts) |
| `__init__.py` | -- | Exports `KalshiAuth`, `KalshiClient`, `KalshiWebSocket` |

### polymarket/

| File | Key Classes | Purpose |
|------|-------------|---------|
| `auth.py` | `PolymarketAuth` | HMAC-SHA256 signing (base64url secret); `from_env()`, `sign(method, path, body)` |
| `client.py` | `PolymarketClient`, `PolymarketClientConfig` | REST client: 3 API endpoints (CLOB, Gamma, Data), rate-limited, retried; batch orders (15/req), cancel-all, USDC balance (6-decimal atomic units -> cents) |
| `schemas.py` | `parse_order`, `parse_fill`, `parse_position`, `parse_orderbook`, `parse_market_data`, `parse_contract`, `build_create_order_body` | Bidirectional Polymarket JSON conversion: dollar-to-cents price conversion, BUY/SELL -> YES/NO side mapping, multi-field lookups for camelCase/snake_case variants |
| `websocket.py` | `PolymarketWebSocket`, `LocalOrderBook` | Real-time streaming: price_change, book (snapshot + delta), trade notifications; auto-reconnect; no auth required for public channels |
| `__init__.py` | -- | Exports `PolymarketAuth`, `PolymarketClient`, `PolymarketWebSocket` |

### alpaca/

| File | Key Classes | Purpose |
|------|-------------|---------|
| `auth.py` | `AlpacaAuth` | API key auth (2 headers: `APCA-API-KEY-ID`, `APCA-API-SECRET-KEY`); paper/live/data URL dispatch |
| `client.py` | `AlpacaClient` | REST client: equity spot + options (chain, snapshot, order), fractional shares, paper/live mode, rate-limited |
| `schemas.py` | `AlpacaAccount`, `AlpacaOrder`, `AlpacaPosition`, `AlpacaQuote`, `AlpacaOptionsContract`, `AlpacaOptionsSnapshot` | Alpaca JSON → internal dataclasses; dollars-to-cents conversion, OCC symbol parsing for options |
| `__init__.py` | -- | Exports `AlpacaAuth`, `AlpacaClient` |

### tradier/

| File | Key Classes | Purpose |
|------|-------------|---------|
| `auth.py` | `TradierAuth` | Bearer access-token auth (`Authorization: Bearer <token>`); `from_env()` reads `TRADIER_ACCESS_TOKEN` (or `TRADIER_API_KEY`) + `TRADIER_ACCOUNT_ID` + `TRADIER_SANDBOX`; sandbox/live share ONE host per env |
| `client.py` | `TradierClient` | REST client: all 9 MarketClient ABC methods (equity limit orders form-encoded) + extras — `place_option_order` (single-leg, open/close side), `get_option_chain`/`get_option_expirations` (greeks), `get_history`, `get_account_summary`; token-bucket rate-limit + exp-backoff retry |
| `schemas.py` | `TradierBalances`, `TradierPosition`, `TradierOrder`, `TradierQuote`, `_items`, `is_occ_option_symbol` | Tradier JSON → internal dataclasses; `_items` normalizes Tradier's single/list/`"null"` collection collapse; OCC detection routes options to `us_option` (×100 multiplier); numbers-in-dollars → cents |
| `__init__.py` | -- | Exports `TradierAuth`, `TradierClient` |

### public/

| File | Key Classes | Purpose |
|------|-------------|---------|
| `auth.py` | `PublicAuth` | Bearer token auth via official SDK; `from_env()` reads `PUBLIC_API_SECRET` + `PUBLIC_ACCOUNT_ID`; produces `ApiKeyAuthConfig` for SDK |
| `client.py` | `PublicClient` | SDK wrapper: all 9 MarketClient ABC methods + 18 Public-specific extras (options chain/greeks, preflight, multi-leg, fractional/notional orders, price streaming, strategy preflight, batch quotes, cancel-and-replace, instrument discovery) |
| `schemas.py` | `sdk_order_to_sibyl`, `sdk_position_to_sibyl`, `sdk_quote_to_orderbook`, `sdk_quote_to_market_data`, `build_order_request`, `sdk_instrument_to_contract` | SDK Pydantic models → Sibyl dataclasses; Decimal→cents conversion (ROUND_HALF_UP), status/side mapping, extended hours support |
| `__init__.py` | -- | Exports `PublicAuth`, `PublicClient` |

## Auth Comparison

| | Kalshi | Polymarket | Alpaca |
|---|---|---|---|
| **Scheme** | RSA-PSS (SHA-256) | HMAC-SHA256 | API key (plaintext) |
| **Key type** | PEM RSA private key | Base64url-encoded secret | API key + secret strings |
| **Signature message** | `{timestamp_ms}{METHOD}{path}` | `{timestamp_s}{METHOD}{path}[{body}]` | N/A (key in header) |
| **Timestamp unit** | Milliseconds | Seconds | N/A |
| **Includes body** | No | Yes (if present) | N/A |
| **Headers** | 3: `KALSHI-ACCESS-KEY`, `KALSHI-ACCESS-TIMESTAMP`, `KALSHI-ACCESS-SIGNATURE` | 5: `POLY_ADDRESS`, `POLY_SIGNATURE`, `POLY_TIMESTAMP`, `POLY_API_KEY`, `POLY_PASSPHRASE` | 2: `APCA-API-KEY-ID`, `APCA-API-SECRET-KEY` |
| **WebSocket auth** | RSA-PSS signed upgrade headers | Not required (public channels) | JSON `{"action":"auth","key":"...","secret":"..."}` |
| **Library** | `cryptography` (hazmat RSA) | `hmac` + `hashlib` (stdlib) | None (plaintext headers) |

## Environment Variables

### Kalshi

```bash
KALSHI_KEY_ID=your-api-key-id          # From Kalshi dashboard
KALSHI_PRIVATE_KEY=-----BEGIN RSA...   # PEM inline, or path to .pem file
```

### Polymarket

```bash
POLYMARKET_API_KEY=uuid-api-key        # From Polymarket dashboard
POLYMARKET_API_SECRET=base64url...     # Base64url-encoded HMAC secret
POLYMARKET_PASSPHRASE=your-passphrase  # Sent with every request
POLYMARKET_ADDRESS=0x...               # Polygon wallet address (checksummed)
```

### Alpaca

```bash
ALPACA_API_KEY=your-api-key-id        # From Alpaca dashboard
ALPACA_API_SECRET=your-secret         # From Alpaca dashboard
ALPACA_PAPER=true                     # Use paper trading endpoint
```

### Public.com

```bash
PUBLIC_API_SECRET=your-secret-key     # From https://public.com/settings/v2/api
PUBLIC_ACCOUNT_ID=your-account-id     # Brokerage account ID (e.g. ${PUBLIC_ACCOUNT_ID})
```

### Tradier

```bash
TRADIER_ACCESS_TOKEN=your-token       # From https://dash.tradier.com (or sandbox)
TRADIER_ACCOUNT_ID=VA35727637         # Account number scoping /accounts/{id}/*
TRADIER_SANDBOX=true                  # true = sandbox host + paper; false = live
```

> Sandbox and production have **separate tokens AND hosts** — a sandbox token
> only works with `TRADIER_SANDBOX=true`. Smoke test: `uv run python
> scripts/test_tradier_connection.py`.

## Exchange Feature Comparison

| Feature | Kalshi | Polymarket |
|---------|--------|------------|
| **Base URL** | `api.elections.kalshi.com/trade-api/v2` | 3 endpoints: CLOB, Gamma, Data |
| **Demo mode** | Yes (`demo-api.kalshi.co`) | No |
| **Contract IDs** | Tickers (`KXNFL-26-SPREAD-KC-BUF-3.5`) | Token IDs (ERC-1155 conditional tokens) |
| **Price format** | Cents (int, 1-99) | Dollars (float/string, 0.01-0.99) |
| **Order types** | Limit only | GTC, GTD, FOK |
| **Batch orders** | 20 per request | 15 per request |
| **Rate limits** | 10 writes/s, 20 reads/s (Basic) | ~10 writes/s, ~20 reads/s (conservative) |
| **Collateral** | USD (cents) | USDC on Polygon (6 decimal atomic units) |
| **Orderbook format** | `[[price, qty], ...]` arrays (YES/NO sides) | `[{price, size}, ...]` objects (bids/asks) |
| **Order statuses** | resting, executed, canceled | live, matched, delayed, unmatched |
| **WebSocket URL** | `wss://api.elections.kalshi.com/.../ws/v2` | `wss://ws-subscriptions-clob.polymarket.com/ws/market` |
| **WS channels** | ticker, orderbook_delta, fill | market, book, book_delta, trade |
| **WS seq tracking** | Yes (gap detection -> resubscribe) | No (monotonic time-based) |
| **HTTP library** | httpx (HTTP/2) | httpx (HTTP/2 if h2 installed) |
| **Connection pool** | 20 max, 10 keepalive | 20 max, 10 keepalive (x3 clients) |
| **US access** | Regulated (available) | Global only (US waitlist for polymarket.us) |

## API Endpoint Map

### Kalshi (single base URL)

| Operation | Method | Path |
|-----------|--------|------|
| Place order | POST | `/portfolio/orders` |
| Cancel order | DELETE | `/portfolio/orders/{id}` |
| Get order | GET | `/portfolio/orders/{id}` |
| Get positions | GET | `/portfolio/positions` |
| Get balance | GET | `/portfolio/balance` |
| Get fills | GET | `/portfolio/fills` |
| Get orderbook | GET | `/markets/{id}/orderbook` |
| Get market data | GET | `/markets/{id}` |
| Batch place | POST | `/portfolio/orders/batched` |
| Batch cancel | DELETE | `/portfolio/orders/batched` |
| List events | GET | `/events` |
| List markets | GET | `/markets` |
| Exchange status | GET | `/exchange/status` |

### Polymarket (three base URLs)

| Operation | Method | Path | API |
|-----------|--------|------|-----|
| Place order | POST | `/order` | CLOB |
| Cancel order | DELETE | `/order` | CLOB |
| Get order | GET | `/data/order/{id}` | CLOB |
| Cancel all | DELETE | `/cancel-all` | CLOB |
| Batch place | POST | `/orders` | CLOB |
| Get balance | GET | `/balance-allowance` | CLOB |
| Get orderbook | GET | `/book` | CLOB |
| Get price | GET | `/price` | CLOB |
| Get positions | GET | `/positions` | Data |
| Get fills | GET | `/activity` | Data |
| Get contract | GET | `/markets/{id}` | Gamma |

## WebSocket Channels

### Kalshi

```
  subscribe ──▶ ticker            → on_ticker(MarketData)
  subscribe ──▶ orderbook_delta   → on_orderbook(OrderBook)  [snapshot + seq deltas]
  subscribe ──▶ fill              → on_fill(Fill)             [authenticated]
```

### Polymarket

```
  subscribe ──▶ market            → on_ticker(MarketData)     [price_change events]
  subscribe ──▶ book              → on_orderbook(OrderBook)   [snapshot + delta]
  subscribe ──▶ (trade events)    → on_fill(Fill)
```

Both clients maintain `LocalOrderBook` state from snapshots + incremental deltas, auto-reconnect with configurable max attempts, and expose `get_orderbook(id)` for the locally-maintained book.

## Retry and Rate Limiting

Both clients share the same resilience pattern:

```
  Request ──▶ TokenBucket (read/write) ──▶ Auth headers ──▶ HTTP
                                                             │
                                                     ┌──────┴──────┐
                                                     │  Response   │
                                                     ├─────────────┤
                                                     │ 200/201     │ → return
                                                     │ 429         │ → backoff + retry
                                                     │ 5xx         │ → backoff + retry
                                                     │ 404         │ → ContractNotFoundError
                                                     │ 400/403     │ → OrderRejectedError
                                                     │ ConnectErr  │ → backoff + retry
                                                     │ Timeout     │ → backoff + retry
                                                     └─────────────┘
  Backoff: exponential with jitter, base 100ms (429: 500ms), max 3 retries
```
