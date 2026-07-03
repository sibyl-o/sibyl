# Markets

Exchange abstraction layer for prediction market trading. Defines the `MarketClient` ABC, core dataclasses (Order, Position, OrderBook), and a paper trading simulator. All monetary values are stored in **cents** (1-99 = 1-99% implied probability).

## Architecture

```
                              MarketClient (ABC)
                   ┌──────────────┼──────────────┐
                   │              │              │
            KalshiClient  PolymarketClient  PaperMarketClient
           (exchanges/)    (exchanges/)      (markets/)
                   │              │              │
                   └──────┬───────┘              │
                          │                      │
                   Live exchanges          Simulation
                                    (identical interface)

  Design principle: if it works with PaperMarketClient, it works live.
```

Strategies code against `MarketClient`, never against a specific exchange. The `MarketRouter` maps contract IDs to domain-specific strategies via prefix matching.

```
  Contract ID ──▶ MarketRouter ──▶ DomainConfig ──▶ Strategy
                  (prefix match)
                  "KXNFL-..."  → nfl   → NFLDirectional
                  "KXBTC-..."  → crypto → CryptoDirectional
```

## Component Table

| File | Purpose |
|------|---------|
| `base.py` | `MarketClient` ABC, enums (`Side`, `OrderStatus`, `OrderType`, `ContractType`), dataclasses (`Order`, `Fill`, `Position`, `OrderBook`, `OrderBookLevel`, `Contract`, `MarketData`), error hierarchy |
| `paper_client.py` | `PaperMarketClient` -- in-memory exchange simulator with synthetic order book, fill logic, position tracking, settlement. Quote provenance (quote-fix): `update_quote()` installs a REAL two-sided venue quote (`kalshi_live` + freshness timestamp; one-sided/crossed fetches rejected), `quote_quality()` exposes source/age/spread for the `[trader.quote_quality]` gate, and `set_price()` can never displace a `kalshi_live` quote |
| `market_router.py` | `MarketRouter` -- routes contract IDs to domain strategies via longest-prefix-first matching; `DomainConfig` per-domain registration |
| `__init__.py` | Package marker (empty) |

## MarketClient ABC

9 abstract methods that every exchange implementation must provide:

| Method | Returns | Description |
|--------|---------|-------------|
| `place_order(order)` | `Order` | Submit limit order, returns updated status + exchange ID |
| `cancel_order(order_id)` | `Order` | Cancel a resting order |
| `get_order(order_id)` | `Order` | Current state of an order |
| `get_positions()` | `list[Position]` | All open positions |
| `get_balance_cents()` | `int` | Account balance in cents |
| `get_orderbook(contract_id)` | `OrderBook` | Current order book snapshot |
| `get_market_data(contract_id)` | `MarketData` | Latest price/volume/OI |
| `get_contract(contract_id)` | `Contract` | Contract metadata |
| `get_fills(order_id=None)` | `list[Fill]` | Executed trades, optionally filtered |

Two default virtual methods with exchange-specific overrides:

| Method | Default | Override |
|--------|---------|----------|
| `batch_place_orders(orders)` | Sequential loop | Kalshi: batch API (20/req), Polymarket: batch API (15/req) |
| `cancel_all_orders(contract_id)` | No-op | Kalshi: batch cancel, Polymarket: cancel-all endpoint |

## Core Dataclasses

All prices in cents (1-99). Validation in `__post_init__`.

```
  Order
  ├── order_id, contract_id, side (YES/NO)
  ├── price_cents (1-99), quantity (>= 1)
  ├── status: PENDING → OPEN → PARTIAL → FILLED / CANCELLED / REJECTED
  ├── filled_quantity, avg_fill_price_cents
  ├── strategy (which strategy placed this)
  └── exchange_order_id (exchange-assigned)

  Fill (immutable trade record)
  ├── fill_id, order_id, contract_id
  ├── side, price_cents, quantity, fee_cents
  └── executed_at

  Position
  ├── contract_id, side, quantity, avg_entry_cents
  ├── unrealized_pnl_cents(current_price)
  └── update_from_fill(fill)  -- adds or reduces position

  OrderBook
  ├── yes_bids (descending), yes_asks (ascending)
  ├── best_bid_cents, best_ask_cents, mid_price_cents
  ├── spread_cents, is_crossed
  └── YES bid at X = NO ask at (100-X)

  Contract
  ├── contract_id, event_id, title, contract_type
  ├── domain, strike, expiry
  └── last_price_cents, volume, open_interest, is_active

  MarketData
  ├── contract_id, last_price_cents
  ├── yes_bid_cents, yes_ask_cents
  ├── volume_24h, open_interest
  └── implied_prob (midpoint / 100)
```

## Error Hierarchy

```
  MarketError
  ├── OrderRejectedError        Order rejected by exchange
  ├── InsufficientBalanceError   Not enough balance
  ├── RateLimitError             Rate limit exceeded (retry_after_ms)
  ├── ContractNotFoundError      Contract ID not found
  └── ConnectionError            Lost connection to exchange
```

## PaperMarketClient

Simulates a prediction market with realistic fill logic:

| Feature | Detail |
|---------|--------|
| Fill logic | YES buy fills at ask when limit >= ask; NO buy fills at (100 - bid) |
| Resting orders | Orders below spread rest on book, fill on `set_price()` tick |
| Order book | Synthetic 5-level depth per side, configurable spread |
| Balance tracking | Reserve on submit, refund on cancel, adjust on fill |
| Position tracking | VWAP entry, update on fill, flip on side reversal |
| Settlement | `settle_contract(id, outcome_yes)` -- pays 100c/contract to winners |
| Diagnostics | `total_pnl_cents`, `open_order_count`, `summary()` |

```python
# Quick start
client = PaperMarketClient(initial_balance_cents=100_000)  # $1,000
client.register_contract("KXBTC-26JAN01-BTC-60000", mid_price_cents=55)

order = Order(
    order_id="test-1",
    contract_id="KXBTC-26JAN01-BTC-60000",
    side=Side.YES,
    price_cents=57,
    quantity=10,
)
result = await client.place_order(order)
# result.status == OrderStatus.FILLED (limit crossed the ask)
```

## MarketRouter

Routes contract IDs to domain strategies via prefix matching. Prefixes matched longest-first (most specific wins). Strategy instances are lazily created and cached.

```python
router = MarketRouter()
router.register_domain(DomainConfig(
    domain_name="nfl",
    contract_prefix="KXNFL",
    strategy_factory=lambda: NFLDirectional(),
))
strategy = router.get_strategy("KXNFL-26-AFC-KC")  # Returns cached NFLDirectional
```
