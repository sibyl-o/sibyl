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
| Alpaca | API key (`ALPACA_API_KEY`, `ALPACA_API_SECRET`) | `exchanges/alpaca/` |
| Kraken | HMAC-SHA512 nonce (`KRAKEN_API_KEY`, `KRAKEN_API_SECRET`) | `exchanges/kraken/` |
| IBKR | Socket to IB Gateway (localhost:4001/4002) | `exchanges/ibkr/` |
| Public.com | Bearer token via SDK (`PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`) | `exchanges/public/` |
| Tradier | Bearer access token (`TRADIER_ACCESS_TOKEN`, `TRADIER_ACCOUNT_ID`, `TRADIER_SANDBOX`) | `exchanges/tradier/` |
| Ironbeam | Username+API-key → Bearer token (`IRONBEAM_USERNAME`, `IRONBEAM_API_KEY`, `IRONBEAM_ACCOUNT_ID`, `IRONBEAM_LIVE`) | `exchanges/ironbeam/` |
| Bybit | HMAC (`BYBIT_API_KEY`, `BYBIT_API_SECRET`, `BYBIT_TESTNET`) — standalone, NOT a `MarketClient` subclass | `exchanges/bybit/` |
| Paper | No auth (exchange-agnostic) | `markets/paper_client.py` |

## Per-venue gotchas (moved out of root CLAUDE.md — these are NOT derivable)

- **Alpaca** — the OCaml dx engine fleet (`sibyl-dx-paper` + 8 `sibyl-strat@`
  arms + `sibyl-dx-paper-covered-call` + `sibyl-options-proxy`) runs on a
  SEPARATE Alpaca paper account ("sibyl-dx"), isolated from Festina's equity
  book, via a gmk-only systemd drop-in `EnvironmentFile=/etc/sibyl/alpaca-dx.env`
  (parsed after the unit's own `EnvironmentFile=/etc/sibyl/env`, so it wins).
  **Not yet in this repo** — the drop-ins live only under
  `~/.config/systemd/user/<unit>.d/` on gmk. Reason: `flatten_positions` had no
  asset-class filter and placed real sell orders against Festina's HWM/NVDA
  holdings (#1545); the code-level asset-class filter landed separately in
  #1559, and this account split is the complementary operational isolation
  (an ownership/intra-fleet gap remains BY DESIGN — see Serena
  `systems/dx_engine_account_isolation_2026-07-29`).
- **Kalshi** — `KALSHI_PRIVATE_KEY` accepts a PEM inline OR a file path.
- **Polymarket** — global CLOB integration is complete, but US access needs the
  separate regulated platform (polymarket.us). Operator is on the waitlist, so
  treat this venue as unavailable, not broken.
- **IBKR** — no auth env vars; the Gateway holds the session after a manual
  login. Optional knobs: `IBKR_HOST`, `IBKR_PORT` (4001 live / 4002 paper),
  `IBKR_CLIENT_ID`, `IBKR_PAPER`, `IBKR_MONITOR_CLIENT_ID`,
  `IBKR_MONITOR_INTERVAL_S`. Needs the `ibkr` extra (`ib_async`).
  Products: equities (SMART), CME futures (micro BTC/ETH), ForecastEx
  (BUY-only, 3.83% APY).
  **gmk production** (full saga: Serena
  `handoff/_archive/session_handoff_2026-05-09_ibkr-gateway`): bare-metal IB
  Gateway 10.45 + IBC 3.23.0 under `~/.config/systemd/user/ibgateway.service`,
  headless via Xvfb :99, `ExecStart` wraps `gatewaystart.sh -inline`,
  `Linger=yes` for boot start. Probe `sibyl-ibkr-connectivity.service` (60s) →
  `/tmp/sibyl-ibkr-connectivity.json`, webhook on YELLOW (≥3) / RED (≥10).
  Smoke: `scripts/test_ibkr_connection.py`.
  **Gotchas**: paper password ≠ live password; `gatewaystart.sh` not
  `twsstart.sh`; `-inline` for systemd; do NOT retry paper logins more than
  3-4× — it locks the live parent account.
- **Public.com** — Bearer token via the official SDK, auto-refresh with a 5-min
  buffer. Commission-free equities/options/crypto/ETFs/bonds.
- **Bybit** — US-geo-blocked. Standalone client, not a `MarketClient`.
  `BYBIT_TESTNET` defaults to `true`.
- **Tradier** — sandbox=paper and production=live SHARE ONE HOST per env, with
  separate tokens; `TRADIER_SANDBOX` defaults to `true`. Legacy
  `TRADIER_API_KEY` still accepted.
- **Ironbeam** — stateless HTTPS token, no local gateway daemon (the win over
  IBKR's always-on socket). Fail-safe: defaults to `demo.ironbeamapi.com`;
  only a truthy `IRONBEAM_LIVE` switches to the live host.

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
