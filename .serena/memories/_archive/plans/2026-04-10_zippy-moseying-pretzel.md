# Plan: Public.com Exchange Integration

## Context

Public.com is the user's primary trading brokerage (equities, options, crypto, ETFs, bonds). API key is verified working — 2 accounts (${PUBLIC_ACCOUNT_ID} brokerage, 3CQ09649 RIA), 24 equity positions, 4 open orders. The official Python SDK `publicdotcom-py` v0.1.10 is installed. Goal: enterprise-grade exchange integration following Sibyl's existing patterns.

## Key Architecture Decision

**Wrap the official `AsyncPublicApiClient` SDK** rather than raw httpx. The SDK handles token lifecycle (auto-refresh with 5-min buffer), retry logic (exponential backoff for 429/5xx), and HTTPS enforcement. This avoids reimplementing ~400 lines of auth/retry code and gets free API upgrades. Every other Sibyl exchange uses raw httpx, but this is the right call — the SDK is well-maintained and covers all our needs.

## Implementation

### Phase 1: Foundation

**`src/sibyl/exchanges/public/__init__.py`**
- Export `PublicAuth`, `PublicClient`

**`src/sibyl/exchanges/public/auth.py`** (~50 lines)
- `@dataclass(frozen=True) PublicAuth` with `api_secret`, `account_id`, `validity_minutes=15`
- `from_env()` reads `PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`
- `sdk_auth_config` property → `ApiKeyAuthConfig`
- `sdk_client_config` property → `AsyncPublicApiClientConfiguration`
- No sign()/headers() — SDK handles auth internally

**`src/sibyl/exchanges/public/schemas.py`** (~200 lines)
- `_dollars_to_cents(Decimal) -> int` and `_cents_to_decimal(int) -> Decimal`
- `_PUBLIC_STATUS_MAP` dict: SDK OrderStatus → Sibyl OrderStatus (NEW→PENDING, PARTIALLY_FILLED→PARTIAL, FILLED→FILLED, CANCELLED/EXPIRED/REPLACED→CANCELLED, REJECTED→REJECTED, PENDING_*→OPEN)
- `sdk_order_to_sibyl(sdk_order) -> Order` — convert SDK Order to Sibyl Order
- `sdk_position_to_sibyl(pos) -> Position | None` — filter sub-1-share positions (returns None)
- `sdk_quote_to_orderbook(quote, contract_id) -> OrderBook` — single-level book from NBBO
- `sdk_quote_to_market_data(quote, contract_id) -> MarketData`
- `build_order_request(order) -> OrderRequest` — Sibyl Order → SDK OrderRequest with UUID4 order_id

### Phase 2: Client Core

**`src/sibyl/exchanges/public/client.py`** (~450 lines)
- `PublicClient(MarketClient)` wrapping `AsyncPublicApiClient`
- Lazy SDK init with `asyncio.Lock` (double-checked locking pattern)
- `_call_sdk()` wrapper for centralized error mapping: SDK exceptions → Sibyl exceptions
  - `NotFoundError` → `ContractNotFoundError`
  - `ValidationError` (buying power) → `InsufficientBalanceError`
  - `RateLimitError` → Sibyl `RateLimitError`
  - `AuthenticationError` → `MarketError`
  - `ServerError` → `MarketConnectionError`

9 abstract methods:
| Method | SDK Call | Notes |
|--------|----------|-------|
| `place_order` | `sdk.place_order(OrderRequest)` | Generate UUID4 for SDK, store as exchange_order_id |
| `cancel_order` | `sdk.cancel_order()` then `sdk.get_order()` | Cancel is async, must poll for confirmation |
| `get_order` | `sdk.get_order()` | Convert via `sdk_order_to_sibyl()` |
| `get_positions` | `sdk.get_portfolio()` | Filter sub-1-share, convert remaining |
| `get_balance_cents` | `sdk.get_portfolio()` | Sum equity values from portfolio.equity list |
| `get_orderbook` | `sdk.get_quotes([instrument])` | Single-level book from NBBO quote |
| `get_market_data` | `sdk.get_quotes([instrument])` | Quote → MarketData |
| `get_contract` | `sdk.get_instrument()` | Instrument → Contract |
| `get_fills` | `sdk.get_order()` → derive fill from filled_qty/avg_price | No dedicated fills endpoint |

Public-specific extras (beyond MarketClient ABC):
- `get_options_chain(underlying, expiration)` → `OptionChainResponse`
- `get_option_expirations(symbol)` → `list[str]`
- `get_option_greeks(osi_symbols)` → greeks
- `perform_preflight(request)` → `PreflightResponse`
- `place_multileg_order(request)` → order_id
- `cancel_and_replace(request)` → order_id
- `get_portfolio_raw()` → raw SDK Portfolio
- `get_history(start, end, page_size)` → history page
- `place_fractional_order()` — for sub-integer quantities
- `place_notional_order()` — dollar-amount orders
- `close()` — cleanup SDK client

### Phase 3: Integration Wiring

**`src/sibyl/config/schema.py`** — Add:
```python
@dataclass
class PublicExchangeConfig:
    api_secret: str = ""
    account_id: str = ""
    validity_minutes: int = 15
```
Add `exchange_public: PublicExchangeConfig` to `SibylConfig`.

**`src/sibyl/cli/factory.py`** — Add `"public"` branch in `create_market_client()`.

**`src/sibyl/cli/__init__.py`** — Add Public.com to `sibyl status` exchange table + VALID_EXCHANGES.

### Phase 4: Tests

**`tests/unit/exchanges/public/test_auth.py`** (~60 lines)
- `from_env` reads correct vars, raises on missing

**`tests/unit/exchanges/public/test_schemas.py`** (~150 lines)
- Decimal conversion, status mapping, side mapping, full Order/Position/Quote conversion

**`tests/unit/exchanges/public/test_client.py`** (~300 lines)
- Mock `AsyncPublicApiClient` directly (not httpx transport)
- Test all 9 MarketClient methods + error mapping + close()

## Design Decisions

| Decision | Choice | Why |
|----------|--------|-----|
| Transport | Wrap SDK | Auth tokens, retry, HTTPS handled for free |
| Fractional shares | Filter <1 from `get_positions()`, expose `place_fractional_order()` | Preserves `Order.quantity: int` invariant in ABC |
| OrderType | Keep LIMIT-only in ABC | Avoids cross-cutting enum change across 6 exchanges |
| Intermediate schemas | None — SDK returns typed Pydantic models | Converter functions suffice |
| Cost model | slippage=1c, fee=0 | Public.com is commission-free for equities |

## Files Created (8)
- `src/sibyl/exchanges/public/__init__.py`
- `src/sibyl/exchanges/public/auth.py`
- `src/sibyl/exchanges/public/client.py`
- `src/sibyl/exchanges/public/schemas.py`
- `tests/unit/exchanges/public/__init__.py`
- `tests/unit/exchanges/public/test_auth.py`
- `tests/unit/exchanges/public/test_schemas.py`
- `tests/unit/exchanges/public/test_client.py`

## Files Modified (3)
- `src/sibyl/config/schema.py` — add PublicExchangeConfig + field on SibylConfig
- `src/sibyl/cli/factory.py` — add "public" branch
- `src/sibyl/cli/__init__.py` — add to VALID_EXCHANGES + status display

## Verification
1. `uv run pytest tests/unit/exchanges/public/ -v` — all tests pass
2. Quick smoke test: `python -c "from sibyl.exchanges.public import PublicAuth, PublicClient; ..."` — import succeeds
3. Live connectivity test: instantiate PublicClient, call `get_balance_cents()` and `get_positions()`
