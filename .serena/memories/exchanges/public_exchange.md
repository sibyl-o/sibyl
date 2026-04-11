# Public.com Exchange Integration

## Overview
Public.com is the 6th exchange in Sibyl, and the user's primary brokerage. Unlike all other exchanges (which use raw httpx.AsyncClient), this one wraps the official `publicdotcom-py` SDK (v0.1.10) which handles auth token lifecycle, retry logic, and rate limiting.

## Files
- `src/sibyl/exchanges/public/__init__.py` — exports PublicAuth, PublicClient
- `src/sibyl/exchanges/public/auth.py` — PublicAuth dataclass, from_env(), sdk_auth_config/sdk_client_config properties
- `src/sibyl/exchanges/public/schemas.py` — Decimal→cents conversion, SDK↔Sibyl model converters, status/side mapping, extended hours support
- `src/sibyl/exchanges/public/client.py` — PublicClient(MarketClient) with 9 ABC methods + 18 Public-specific extras
- `tests/unit/exchanges/public/` — 85 tests (test_auth, test_schemas, test_client)

## Auth
- Env vars: `PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`
- SDK handles Bearer token exchange and auto-refresh (5-min buffer before expiry)
- Config: `PublicExchangeConfig` in schema.py, wired in loader.py (TOML + env overrides)

## Key Patterns
- `_call_sdk()` wraps all SDK calls with error translation (7 exception types → Sibyl errors)
- `_TERMINAL_STATUSES` frozenset at module scope for cancel_all_orders
- `_fill_from_sdk_order()` inner helper for UTC-safe fill construction with stable fill_id
- `build_order_request()` supports extended_hours parameter
- Fractional positions (|qty| < 1) filtered from get_positions(); use get_portfolio_raw() for full view

## Public-Specific Methods (beyond MarketClient ABC)
- Options: get_options_chain, get_option_expirations, get_option_greeks
- Preflight: perform_preflight, perform_multileg_preflight, preflight_credit_spread, preflight_debit_spread
- Orders: place_multileg_order, cancel_and_replace (options/crypto only), place_fractional_order, place_notional_order, place_order_tracked (returns AsyncNewOrder for wait_for_fill)
- Data: get_batch_quotes, get_portfolio_raw, get_history, get_all_instruments
- Streaming: subscribe_prices, unsubscribe_prices, unsubscribe_all_prices

## Code Review Status
4 rounds of automated code review (feature-dev:code-reviewer). Round 4 returned 0 issues. 15 total issues found and fixed across rounds 1-3.

## MCP Server
Configured in `~/.claude/mcp.json` as `public-com` using `uvx publicdotcom-mcp-server`.
