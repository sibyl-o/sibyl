# Net-of-Fees Paper Ledger & Dashboard — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Thread real exchange fees through every paper-trading book so realized P&L is net-of-fees, surface fees on the dashboard, and ship a read-only re-fold audit that reports gross→net per book (crypto: +$7,702 → ≈ −$12,040).

**Architecture:** Fill-as-source-of-truth. A venue `CostModel` computes the fee into `Fill.fee_cents`; the paper client deducts it from balance and stamps `Order.fee_cents`; `LiveTrader`/backtester thread that onto `PnLTracker.record_fill` (which already debits cash + realized and accumulates `cumulative_fees_cents`) and the `paper_ledger_events` row. A separate read-only CLI re-folds the historical ledger with synthesized fees. Forward-only for live state; no resets, no live-state rewrites, no production-ledger backfill.

**Tech Stack:** Python 3.12, dataclasses, typer, rich, PostgreSQL (`paper_ledger_events`), pytest, `uv run`.

## Global Constraints

- **Money is integer cents — never floats on any fill/settle/PnL path** (`.claude/rules/positions-ledger.md`).
- **Money invariant must hold:** `cash + open_cost_basis − realized == initial + cumulative_fees`. `PnLTracker.record_fill` already preserves it for a fee (debits cash AND realized, adds to cumulative_fees) — do not double-apply.
- **Shadow ledger is fail-soft and flag-gated** (`SIBYL_PAPER_LEDGER_SHADOW=1`); never break the trading path.
- **Forward-only for live state.** The re-fold audit is READ-ONLY: it must not write `data/paper_*_state.json` or mutate `paper_ledger_events` rows.
- Run tests with `uv run pytest <path> -o "addopts=" -q`. Run `just pre-push` before any push. Commit after each task. Work stays in the `claude/paper-fees-2026-06-23` worktree.
- Kalshi fee is variable: `round(0.07 · P · (1−P) · 100)` cents per contract per side, P = price_cents/100 (already implemented in `KalshiCostModel.fee_cents`).

---

### Task 1: Venue fee models — options model + exchange resolver

**Files:**
- Modify: `src/sibyl/execution/trade_executor.py` (after line 235, the pre-built `*_COSTS` block)
- Test: `tests/unit/execution/test_cost_model_fees.py` (create)

**Interfaces:**
- Consumes: existing `CostModel.fee_cents(fill_price_cents, quantity)` (base, line 103) and `KalshiCostModel.fee_cents` (line 222); pre-built `KALSHI_COSTS, POLYMARKET_COSTS, ALPACA_COSTS, KRAKEN_COSTS, IBKR_EQUITY_COSTS, IBKR_FUTURES_COSTS, FORECASTEX_COSTS`.
- Produces: `ALPACA_OPTIONS_COSTS: CostModel`; `cost_model_for_exchange(exchange: str, *, product: str | None = None) -> CostModel`.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/execution/test_cost_model_fees.py
from sibyl.execution.trade_executor import (
    ALPACA_COSTS,
    ALPACA_OPTIONS_COSTS,
    IBKR_FUTURES_COSTS,
    KALSHI_COSTS,
    KRAKEN_COSTS,
    cost_model_for_exchange,
)


def test_kalshi_variable_fee_is_max_at_midpoint():
    # 0.07 * 0.5 * 0.5 * 100 = 1.75 -> round 2 cents/contract
    assert KALSHI_COSTS.fee_cents(50, 100) == 200
    # 0.07 * 0.1 * 0.9 * 100 = 0.63 -> round 1 cent/contract
    assert KALSHI_COSTS.fee_cents(10, 100) == 100


def test_alpaca_equities_is_free_options_is_65c():
    assert ALPACA_COSTS.fee_cents(15000, 10) == 0
    assert ALPACA_OPTIONS_COSTS.fee_cents(200, 3) == 195  # 65 * 3


def test_kraken_is_pct_of_notional():
    # ceil(5_000_000 * 0.0026) = 13_000 cents/contract * 2
    assert KRAKEN_COSTS.fee_cents(5_000_000, 2) == 26_000


def test_ibkr_futures_is_flat_per_contract():
    assert IBKR_FUTURES_COSTS.fee_cents(100, 5) == IBKR_FUTURES_COSTS.exchange_fee_cents * 5


def test_resolver_maps_exchange_and_product():
    assert cost_model_for_exchange("kalshi") is KALSHI_COSTS
    assert cost_model_for_exchange("kraken") is KRAKEN_COSTS
    assert cost_model_for_exchange("ibkr", product="futures") is IBKR_FUTURES_COSTS
    assert cost_model_for_exchange("alpaca") is ALPACA_COSTS
    assert cost_model_for_exchange("alpaca", product="options") is ALPACA_OPTIONS_COSTS
    assert cost_model_for_exchange("totally-unknown") is KALSHI_COSTS  # safe default
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/execution/test_cost_model_fees.py -o "addopts=" -q`
Expected: FAIL — `ImportError: cannot import name 'ALPACA_OPTIONS_COSTS'` / `cost_model_for_exchange`.

- [ ] **Step 3: Add the options model and resolver**

Insert in `src/sibyl/execution/trade_executor.py` immediately after line 235 (`FORECASTEX_COSTS = ...`):

```python
# Alpaca options: $0.65/contract commission (equities/ETFs are commission-free
# → ALPACA_COSTS with exchange_fee_cents=0). Options are a distinct product.
ALPACA_OPTIONS_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=65, exchange_fee_pct=0.0)


def cost_model_for_exchange(exchange: str, *, product: str | None = None) -> CostModel:
    """Resolve the per-fill cost model for a venue (and product where it matters).

    Used by the paper client (forward fee accrual) and the fee-audit re-fold.
    Defaults to Kalshi's variable model — the dominant paper venue — for any
    unrecognised exchange so an unknown book over-, never under-, counts fees.
    """
    ex = (exchange or "").lower()
    prod = (product or "").lower()
    if ex == "alpaca":
        return ALPACA_OPTIONS_COSTS if prod == "options" else ALPACA_COSTS
    if ex == "ibkr":
        return IBKR_FUTURES_COSTS if prod == "futures" else IBKR_EQUITY_COSTS
    return {
        "kalshi": KALSHI_COSTS,
        "polymarket": POLYMARKET_COSTS,
        "kraken": KRAKEN_COSTS,
        "public": ALPACA_COSTS,  # commission-free equities
        "forecastex": FORECASTEX_COSTS,
    }.get(ex, KALSHI_COSTS)
```

> NOTE (open question from spec): `IBKR_FUTURES_COSTS.exchange_fee_cents = 4` is a placeholder magnitude. Leave the constant unchanged in this task (changing it shifts the live edge gate); the audit honours whatever the constant is. File a follow-up if the real micro-future commission differs.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/execution/test_cost_model_fees.py -o "addopts=" -q`
Expected: PASS (6 tests).

- [ ] **Step 5: Commit**

```bash
cd /Users/dro/rice/sibyl-paper-fees
git add src/sibyl/execution/trade_executor.py tests/unit/execution/test_cost_model_fees.py
git commit -m "feat(costs): alpaca-options fee model + exchange->cost-model resolver"
```

---

### Task 2: `Order.fee_cents` field

**Files:**
- Modify: `src/sibyl/markets/base.py` (Order dataclass, lines 97–120; field beside `avg_fill_price_cents` at 112)
- Test: `tests/unit/markets/test_order_fee_field.py` (create)

**Interfaces:**
- Produces: `Order.fee_cents: int = 0` (cumulative exchange fee across the order's fills).

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/markets/test_order_fee_field.py
from sibyl.markets.base import Order, OrderType, Side


def _order() -> Order:
    return Order(
        order_id="o1",
        contract_id="KXBTC-26JUN2111-B63950",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        order_type=OrderType.LIMIT,
    )


def test_order_fee_cents_defaults_zero_and_is_settable():
    o = _order()
    assert o.fee_cents == 0
    o.fee_cents += 17
    assert o.fee_cents == 17
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/markets/test_order_fee_field.py -o "addopts=" -q`
Expected: FAIL — `TypeError`/`AttributeError` (no `fee_cents` on Order). *(If the `Order(...)` kwargs differ from the real constructor, read `base.py:97-119` and adjust the test's constructor args — keep the assertion.)*

- [ ] **Step 3: Add the field**

In `src/sibyl/markets/base.py`, in the `Order` dataclass right after line 112 (`avg_fill_price_cents: int = 0`), add:

```python
    fee_cents: int = 0  # Cumulative exchange fee across this order's fills
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/markets/test_order_fee_field.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/markets/base.py tests/unit/markets/test_order_fee_field.py
git commit -m "feat(markets): add Order.fee_cents to carry per-order exchange fee"
```

---

### Task 3: Paper client variable-fee injection

**Files:**
- Modify: `src/sibyl/markets/paper_client.py` (`__init__` 136–149; `_try_fill_order` 582–596)
- Test: `tests/unit/markets/test_paper_client_fees.py` (create)

**Interfaces:**
- Consumes: `CostModel` (Task 1), `Order.fee_cents` (Task 2).
- Produces: `PaperMarketClient(fee_model: CostModel | None = None)`; fills carry the venue fee; `order.fee_cents` accumulates it.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/markets/test_paper_client_fees.py
import asyncio

from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.markets.base import Order, OrderType, Side
from sibyl.markets.paper_client import PaperMarketClient


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_paper_fill_charges_variable_kalshi_fee():
    client = PaperMarketClient(
        initial_balance_cents=1_000_000,
        default_spread_cents=2,
        fee_model=KALSHI_COSTS,
        ioc_mode=True,
    )
    order = Order(
        order_id="o1",
        contract_id="KXBTC-26JUN2111-B63950",
        side=Side.YES,
        quantity=100,
        price_cents=50,
        order_type=OrderType.MARKET,
    )
    fills = _run(client.place_order(order))
    assert fills, "expected an immediate fill in IOC mode"
    # 0.07*0.5*0.5*100 = 1.75 -> 2c/contract * 100 = 200c
    total_fee = sum(f.fee_cents for f in fills)
    assert total_fee == 200
    stored = _run(client.get_order(order.order_id))
    assert stored.fee_cents == 200
```

> If `place_order`/`get_order` are not the exact async entrypoints (read `paper_client.py` for the public API and the existing tests under `tests/unit/markets/`), adapt the harness — but keep the two assertions (fill fee == 200, order.fee_cents == 200).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/markets/test_paper_client_fees.py -o "addopts=" -q`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'fee_model'`.

- [ ] **Step 3: Inject the fee model**

In `src/sibyl/markets/paper_client.py` `__init__` (add a param after line 140 `fee_per_contract_cents: int = 0,`):

```python
        fee_model: "CostModel | None" = None,
```
and after line 149 (`self._fee_cents = fee_per_contract_cents`):
```python
        self._fee_model = fee_model
```
Add the import at top of the file (TYPE_CHECKING block or direct):
```python
from sibyl.execution.trade_executor import CostModel
```

In `_try_fill_order`, replace the fill construction's fee (line 589 `fee_cents=self._fee_cents * fill_qty,`). First compute the fee just before `fill = Fill(` (line 582):

```python
        if self._fee_model is not None:
            fill_fee_cents = self._fee_model.fee_cents(fill_price, fill_qty)
        else:
            fill_fee_cents = self._fee_cents * fill_qty
```
then line 589 becomes:
```python
            fee_cents=fill_fee_cents,
```
and after line 595 (`order.avg_fill_price_cents = fill_price`) add:
```python
        order.fee_cents += fill_fee_cents
```

(`actual_cost = fill_price * fill_qty + fill.fee_cents` at 603 already deducts the fee from balance — no change.)

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/markets/test_paper_client_fees.py -o "addopts=" -q`
Expected: PASS. Then regression: `uv run pytest tests/unit/markets/ -o "addopts=" -q`.

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/markets/paper_client.py tests/unit/markets/test_paper_client_fees.py
git commit -m "feat(paper): apply venue cost-model fee to paper fills + stamp Order.fee_cents"
```

---

### Task 4: Wire the fee model in the factory

**Files:**
- Modify: `src/sibyl/cli/factory.py` (`create_market_client` paper branch, 347–354)
- Test: `tests/unit/cli/test_factory_paper_fee_model.py` (create)

**Interfaces:**
- Consumes: `cost_model_for_exchange` (Task 1), `PaperMarketClient(fee_model=...)` (Task 3).

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/cli/test_factory_paper_fee_model.py
from sibyl.cli.factory import create_market_client
from sibyl.config.loader import load_config  # adjust import to the real loader
from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.markets.paper_client import PaperMarketClient


def test_paper_kalshi_client_gets_kalshi_fee_model(tmp_path):
    cfg = load_config("configs/paper_crypto.toml")  # any kalshi paper config
    client = create_market_client(cfg, exchange="kalshi", paper=True)
    assert isinstance(client, PaperMarketClient)
    assert client._fee_model is KALSHI_COSTS
```

> Use whatever config-loading helper the existing factory tests use (`tests/unit/cli/`). The assertion that matters: a paper Kalshi client carries `KALSHI_COSTS`.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/cli/test_factory_paper_fee_model.py -o "addopts=" -q`
Expected: FAIL — `client._fee_model is None`.

- [ ] **Step 3: Pass the resolved model**

In `src/sibyl/cli/factory.py`, replace the paper branch return (350–354) with:

```python
        from sibyl.execution.trade_executor import cost_model_for_exchange

        return PaperMarketClient(
            initial_balance_cents=config.risk.bankroll_cents,
            default_spread_cents=config.trader.paper_spread_cents,
            fee_model=cost_model_for_exchange(exchange, product=config.trader.product),
            ioc_mode=False,  # Maker orders rest on book for realistic fills
        )
```

> `config.trader.product` may not exist. If it doesn't, pass `product=None` (only Alpaca/IBKR need the product split, and Alpaca paper uses the real Alpaca client at line 338, not this branch). Confirm by reading `config/schema.py`; prefer `getattr(config.trader, "product", None)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/cli/test_factory_paper_fee_model.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/cli/factory.py tests/unit/cli/test_factory_paper_fee_model.py
git commit -m "feat(factory): wire venue cost-model into paper client fee accrual"
```

---

### Task 5: Thread `Order.fee_cents` into PnLTracker + shadow ledger

**Files:**
- Modify: `src/sibyl/execution/live_trader.py` (record_fill 2096–2101; `_shadow_ledger_fill` LedgerEvent 706–720)
- Modify: `src/sibyl/backtesting/walk_forward_live.py` (record_fill 1140–1145)
- Test: `tests/unit/execution/test_live_trader_fee_threading.py` (create)

**Interfaces:**
- Consumes: `Order.fee_cents` (Task 2). `PnLTracker.record_fill(..., fee_cents=...)` and `LedgerEvent(..., fee_cents=...)` already accept it.

- [ ] **Step 1: Write the failing test** (captures the shadow ledger event the producer builds)

```python
# tests/unit/execution/test_live_trader_fee_threading.py
import sibyl.execution.live_trader as lt
from sibyl.markets.base import Order, OrderType, Side


class _CapturingTracker:
    def __init__(self):
        self.calls = []

    def record_fill(self, contract_id, side, price_cents, quantity, fee_cents=0):
        self.calls.append({"fee_cents": fee_cents, "price": price_cents, "qty": quantity})


def test_shadow_ledger_fill_carries_order_fee(monkeypatch):
    captured = {}

    def _fake_append(event, *, db=None):
        captured["event"] = event
        return True

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", _fake_append)

    trader = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
    trader._process_ledger_domain = lambda: "crypto"
    trader._resolve_ledger_domain = lambda cid: "crypto"
    trader._ledger_account = lambda: "paper"
    order = Order(
        order_id="o1", contract_id="KXBTC-26JUN2111-B63950", side=Side.YES,
        quantity=100, price_cents=50, order_type=OrderType.MARKET,
    )
    order.filled_quantity = 100
    order.fee_cents = 200
    trader._shadow_ledger_fill(order, 50)
    assert captured["event"].fee_cents == 200
```

> `LiveTrader.__new__` + attribute stubs avoids the full constructor. If `_shadow_ledger_fill` references other attributes, stub them the same way (read 689–722).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/execution/test_live_trader_fee_threading.py -o "addopts=" -q`
Expected: FAIL — `captured["event"].fee_cents == 0`.

- [ ] **Step 3: Thread the fee at all three call sites**

`live_trader.py` 2096–2101 → add the kwarg:
```python
        self._pnl_tracker.record_fill(
            order.contract_id,
            order.side,
            fill_price,
            order.filled_quantity,
            fee_cents=getattr(order, "fee_cents", 0),
        )
```
`live_trader.py` `_shadow_ledger_fill` LedgerEvent (707–719) → add `fee_cents=getattr(order, "fee_cents", 0),` (e.g. after the `price_cents=fill_price,` line 714):
```python
                    price_cents=fill_price,
                    fee_cents=getattr(order, "fee_cents", 0),
```
`walk_forward_live.py` 1140–1145 → mirror the record_fill kwarg:
```python
        self._pnl_tracker.record_fill(
            order.contract_id,
            order.side,
            fill_price,
            order.filled_quantity,
            fee_cents=getattr(order, "fee_cents", 0),
        )
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/execution/test_live_trader_fee_threading.py -o "addopts=" -q`
Expected: PASS. Regression: `uv run pytest tests/unit/execution/ -o "addopts=" -q`.

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/execution/live_trader.py src/sibyl/backtesting/walk_forward_live.py tests/unit/execution/test_live_trader_fee_threading.py
git commit -m "feat(ledger): thread Order.fee_cents into PnLTracker + shadow ledger fill"
```

---

### Task 6: Read-only re-fold fee audit (`sibyl paper fee-audit`)

**Files:**
- Modify: `src/sibyl/learning/paper_ledger.py` (add `fold_with_synthetic_fees` after `fold_to_tracker`, line 294)
- Modify: `src/sibyl/cli/paper_cli.py` (add `fee_audit` command after `status`/`reconcile`)
- Test: `tests/unit/learning/test_fee_audit_fold.py` (create)

**Interfaces:**
- Consumes: `LedgerEvent`, `load_events`, `fold_to_tracker` (paper_ledger), `cost_model_for_exchange` (Task 1).
- Produces: `fold_with_synthetic_fees(events, initial_equity_cents, cost_model) -> PnLTracker`; CLI `sibyl paper fee-audit [--domain X] [--json]`.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/learning/test_fee_audit_fold.py
from datetime import UTC, datetime

from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.learning.paper_ledger import (
    LedgerEvent,
    fold_to_tracker,
    fold_with_synthetic_fees,
)


def _fill(cid, side, price, qty):
    return LedgerEvent(
        domain="crypto", account="paper", event_type="fill", contract_id=cid,
        side=side, quantity=qty, price_cents=price, fee_cents=0,
        occurred_at=datetime(2026, 6, 10, tzinfo=UTC), idempotency_key=cid + side + str(price),
    )


def test_synthetic_fees_reduce_realized_by_total_fee():
    events = [
        _fill("KXBTC-A-B1", "yes", 50, 100),   # fee 200
        _fill("KXBTC-A-B1", "no", 50, 100),    # close; fee 200
    ]
    gross = fold_to_tracker(events, 1_000_000)
    net = fold_with_synthetic_fees(events, 1_000_000, KALSHI_COSTS)
    expected_fees = sum(KALSHI_COSTS.fee_cents(e.price_cents, e.quantity) for e in events)
    assert expected_fees == 400
    assert net.cumulative_fees_cents == 400
    assert gross.realized_pnl_cents - net.realized_pnl_cents == 400
```

> Confirm the `PnLTracker` public accessors (`cumulative_fees_cents`, `realized_pnl_cents`) — read `pnl_tracker.py` ~95–135; they may be properties over `_cumulative_fees_cents` / `_realized_pnl_cents`. Adjust accessor names if needed.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/learning/test_fee_audit_fold.py -o "addopts=" -q`
Expected: FAIL — `ImportError: cannot import name 'fold_with_synthetic_fees'`.

- [ ] **Step 3: Add the synthetic-fee fold**

In `src/sibyl/learning/paper_ledger.py`, after `fold_to_tracker` (line 294) add:

```python
def fold_with_synthetic_fees(
    events: list[LedgerEvent], initial_equity_cents: int, cost_model: object
) -> PnLTracker:
    """Like ``fold_to_tracker`` but recompute each fill's fee from ``cost_model``.

    Read-only analysis: the input events are NOT mutated and nothing is written
    back. ``cost_model`` must expose ``fee_cents(price_cents, quantity) -> int``.
    """
    priced: list[LedgerEvent] = []
    for ev in events:
        if ev.event_type == "fill":
            fee = int(cost_model.fee_cents(ev.price_cents, ev.quantity))  # type: ignore[attr-defined]
            priced.append(replace(ev, fee_cents=fee))
        else:
            priced.append(ev)
    return fold_to_tracker(priced, initial_equity_cents)
```

Add `from dataclasses import replace` to the imports at the top of `paper_ledger.py` (it likely already imports `dataclass`; extend it).

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/learning/test_fee_audit_fold.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 5: Add the CLI command**

In `src/sibyl/cli/paper_cli.py`, add after the `reconcile` command:

```python
# Domain -> venue cost model for the re-fold audit. Most paper books are Kalshi
# prediction markets; futures books are IBKR; equities notional books are $0.
_AUDIT_DOMAIN_COSTS: dict[str, str] = {
    "crypto": "kalshi",
    "economics": "kalshi",
    "weather": "kalshi",
    "weather_ensemble": "kalshi",
    "nfl": "kalshi",
    "mlb": "kalshi",
    "nhl": "kalshi",
    "futures": "ibkr",
    "futures_commodity": "ibkr",
}


@paper_app.command(name="fee-audit")
def fee_audit(
    domain: str = typer.Option("", "--domain", help="Audit a single ledger domain."),
    account: str = typer.Option("paper", "--account", help="Ledger account tag."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Re-fold the paper ledger with real venue fees (READ-ONLY).

    Reports gross / fees / net realized per book. Does not write any state
    file or mutate ledger rows. Example: crypto +$7,702 -> ~-$12,040.
    """
    from sibyl.execution.trade_executor import cost_model_for_exchange
    from sibyl.learning.paper_ledger import (
        fold_to_tracker,
        fold_with_synthetic_fees,
        load_events,
    )

    domains = [domain] if domain else list(_AUDIT_DOMAIN_COSTS)
    out = []
    for dom in domains:
        events = load_events(dom, account=account)
        if not events:
            continue
        product = "futures" if dom.startswith("futures") else None
        cm = cost_model_for_exchange(_AUDIT_DOMAIN_COSTS.get(dom, "kalshi"), product=product)
        gross = fold_to_tracker(events, 1_000_000)
        net = fold_with_synthetic_fees(events, 1_000_000, cm)
        fees = gross.realized_pnl_cents - net.realized_pnl_cents
        out.append({
            "domain": dom,
            "fills": sum(1 for e in events if e.event_type == "fill"),
            "gross_realized_cents": gross.realized_pnl_cents,
            "fees_cents": fees,
            "net_realized_cents": net.realized_pnl_cents,
        })

    if as_json:
        console.print(json.dumps(out, default=str, indent=2))
        return
    if not out:
        console.print("[yellow]No ledger events found.[/]")
        return
    table = Table(title="Paper fee audit (read-only re-fold)")
    for col in ("domain", "fills", "gross $", "fees $", "net $"):
        table.add_column(col, justify="right" if col != "domain" else "left")
    for r in out:
        table.add_row(
            r["domain"], str(r["fills"]),
            f"{r['gross_realized_cents']/100:,.2f}",
            f"-{r['fees_cents']/100:,.2f}",
            f"{r['net_realized_cents']/100:,.2f}",
        )
    console.print(table)
```

- [ ] **Step 6: Verify the command imports + lists** (no DB locally → empty is fine)

Run: `uv run sibyl paper fee-audit --json`
Expected: `[]` (local DB has no paper_ledger_events) — proves the command wires up without error.

- [ ] **Step 7: Commit**

```bash
git add src/sibyl/learning/paper_ledger.py src/sibyl/cli/paper_cli.py tests/unit/learning/test_fee_audit_fold.py
git commit -m "feat(paper): read-only fee-audit re-fold (gross->net per book)"
```

---

### Task 7: Surface fees on the dashboard API

**Files:**
- Modify: `src/sibyl/monitoring/ops_dashboard.py` (`read_paper_states` paper-state branch, dict built ~540–545)
- Modify: `src/sibyl/monitoring/portal_routes.py` (`/api/portal/paper_trading` ~3787; `/api/portal/paper-book/summary` ~5219)
- Test: `tests/unit/monitoring/test_dashboard_fees.py` (create)

**Interfaces:**
- Produces: `cumulative_fees_cents` and `gross_pnl_cents` (= realized + fees) on both endpoints' per-book dicts and in `read_paper_states()` output.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_dashboard_fees.py
import json
from pathlib import Path

from sibyl.monitoring.ops_dashboard import DashboardDataReader


def test_read_paper_states_exposes_cumulative_fees(tmp_path: Path):
    state = {
        "initial_equity_cents": 1_000_000,
        "cash_cents": 1_726_177,
        "realized_pnl_cents": 770_265,
        "unrealized_pnl_cents": 12_650,
        "cumulative_fees_cents": 1_974_328,
        "trade_count": 10,
        "winning_trades": 2,
        "positions": {},
        "pnl_history": [],
    }
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "paper_crypto_state.json").write_text(json.dumps(state))
    reader = DashboardDataReader(tmp_path)
    rows = reader.read_paper_states()
    crypto = next(r for r in rows if r.get("domain") == "crypto")
    assert crypto["cumulative_fees_cents"] == 1_974_328
```

> The reader's data-dir convention and state-file glob may differ — read `read_paper_states` (350–) and match the fixture layout. The assertion that matters: the row carries `cumulative_fees_cents`.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/monitoring/test_dashboard_fees.py -o "addopts=" -q`
Expected: FAIL — `KeyError: 'cumulative_fees_cents'`.

- [ ] **Step 3: Add the field in the reader**

In `ops_dashboard.py`, in the paper-state result dict (the one with `"realized_pnl_cents": realized,` near line 544), add:

```python
            "cumulative_fees_cents": int(raw.get("cumulative_fees_cents") or 0),
```

(`raw` is the loaded state JSON in that branch — confirm the local variable name; mirror it for the other two result dicts at ~608 and ~699 using their respective source dict, defaulting 0.)

- [ ] **Step 4: Add the fields in both endpoints**

`portal_routes.py` `/api/portal/paper_trading` per-book dict (~3787) — after `"realized_pnl_cents": ...,` add:
```python
                "cumulative_fees_cents": int(s.get("cumulative_fees_cents") or 0),
                "gross_pnl_cents": int(s.get("realized_pnl_cents") or 0)
                + int(s.get("cumulative_fees_cents") or 0),
```
`/api/portal/paper-book/summary` per-book dict (~5219) — add the same two lines.

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/unit/monitoring/test_dashboard_fees.py -o "addopts=" -q`
Expected: PASS. Regression: `uv run pytest tests/unit/monitoring/ -o "addopts=" -q`.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/monitoring/ops_dashboard.py src/sibyl/monitoring/portal_routes.py tests/unit/monitoring/test_dashboard_fees.py
git commit -m "feat(dashboard): expose cumulative_fees_cents + gross_pnl_cents per paper book"
```

---

### Task 8: Frontend fees / gross-vs-net line

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/paper-trading.html`

**Interfaces:**
- Consumes: `cumulative_fees_cents`, `gross_pnl_cents` from `/api/portal/paper_trading` (Task 7).

- [ ] **Step 1: Add a Fees column / line to the per-book table**

In `paper-trading.html`, find the per-book row template that renders `realized_pnl_cents` (the analyst report noted ~line 3406 in the rendered page; in source it's the `fmtCents`/StatCard row builder). Add a cell using the existing `fmtCents` helper:

```javascript
// in the per-book row builder, next to the realized cell:
`<td class="num muted" title="exchange fees charged">${fmtCents(b.cumulative_fees_cents || 0)}</td>`
```
and add a matching `<th>Fees</th>` header cell next to the Realized header. Where a book shows realized, add a tooltip/subline for gross: `Gross ${fmtCents(b.gross_pnl_cents || 0)}`.

- [ ] **Step 2: Verify locally (manual, no unit test for static HTML)**

Run (background): `uv run python -m sibyl.monitoring.ops_dashboard` (or the documented dashboard entrypoint), open `http://localhost:8271/portal/paper-trading`, confirm the **Fees** column renders (0 locally since the dev DB is empty — non-error render is the pass criterion). Stop the local instance afterward. Do NOT `pkill` a generic dashboard pattern (matches prod per memory).

- [ ] **Step 3: Commit**

```bash
git add src/sibyl/monitoring/static/portal/pages/paper-trading.html
git commit -m "feat(dashboard): show per-book Fees + gross-vs-net on paper-trading page"
```

---

### Task 9: Full verification

- [ ] **Step 1: Local CI mirror**

Run: `just pre-push`
Expected: green (ruff, mypy + pytest on the branch diff, config/OpenAPI/guard drift). Fix anything red.

- [ ] **Step 2: Read-only audit against real gmk ledger** (operator-run; LAN route from this session)

Run (read-only; requires DB access — operator approval): on gmk,
`/home/sibyl/sibyl/.venv/bin/sibyl paper fee-audit --domain crypto --json`
Expected: `gross_realized_cents ≈ +770265`, `fees_cents ≈ 1_974_328`, `net_realized_cents ≈ -1_204_063` (≈ −$12,040). Confirms the audit reproduces the hand computation. Running services are untouched (read-only).

- [ ] **Step 3: Confirm forward path on a fresh fill** (optional smoke)

After deploy, confirm a new paper fill writes a non-zero `paper_ledger_events.fee_cents` and that `data/paper_crypto_state.json` `cumulative_fees_cents` begins increasing.

- [ ] **Step 4: Open PR**

```bash
scripts/end-claude-session.sh paper-fees --pr
```

---

## Self-Review

**Spec coverage:**
- Unified fee model → Task 1 (base `fee_cents` already existed; added options model + resolver). ✓
- Paper client fee injection → Task 3. ✓
- Carry the fee (`Order.fee_cents`) → Task 2. ✓
- Producer seams (factory, live_trader ×2, walk_forward) → Tasks 4, 5. ✓
- Read-only re-fold audit → Task 6. ✓
- Dashboard net + explicit fees line → Tasks 7 (API), 8 (UI). ✓
- All-venues scope → Task 1 resolver covers kalshi/polymarket/kraken/ibkr(eq/fut)/alpaca(eq/opt)/public/forecastex; audit maps domains. Note: Alpaca *forward* fills route through the real Alpaca paper client (factory line 338), not `PaperMarketClient`, so Alpaca-options forward accrual is a documented follow-up — but the audit still prices it. ✓ (gap flagged)
- Forward-only, no resets/rewrites/backfill → audit is read-only (Task 6 docstring + `fold_with_synthetic_fees` uses `replace`, never writes). ✓
- Money invariant preserved → `record_fill` unchanged; tests assert via fold. ✓

**Placeholder scan:** No TBDs. The one explicit "open question" (IBKR futures magnitude) is scoped to not change behavior, with a follow-up note — not a plan gap.

**Type consistency:** `cost_model_for_exchange(exchange, *, product)` (Task 1) used identically in Tasks 4 and 6. `Order.fee_cents` (Task 2) set in Task 3, read in Task 5. `fold_with_synthetic_fees(events, initial, cost_model)` (Task 6) signature matches its test. `cumulative_fees_cents`/`gross_pnl_cents` field names consistent across Tasks 7–8.

**Known adaptation points (flagged inline, not gaps):** exact async entrypoints in `paper_client` tests, the config loader helper, `config.trader.product` existence, and `PnLTracker` accessor names — each task says to read the neighbouring code and adapt the harness while keeping the asserted behavior.
