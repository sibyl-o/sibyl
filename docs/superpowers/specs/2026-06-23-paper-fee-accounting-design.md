# Net-of-Fees Accounting Across the Paper Ledger & Dashboard

**Date:** 2026-06-23
**Status:** Approved design — proceeding to implementation plan
**Branch:** `claude/paper-fees-2026-06-23`

## Problem

Every Sibyl paper-trading book records `cumulative_fees_cents = 0`. Realized P&L is
booked as if fills were free, so paper P&L is overstated by the exchange fees that
real trading would incur.

### Evidence (gmk prod, pulled 2026-06-21)

Main paper crypto book (`data/paper_crypto_state.json`, service `sibyl-paper-crypto`):

- initial equity $10,000 → realized **+$7,702.65 (+78%)**, `cumulative_fees_cents = 0`
  across 8,986 trades; 13 open Kalshi scalar-bracket positions.
- Ledger `paper_ledger_events` (domain=crypto): 14,775 `fill` rows, 1,272,133 contracts,
  avg fill price 52¢, `fee_cents = 0` on every row.

Applying Kalshi's own fee model (`0.07·P·(1−P)` per side, `trade_executor.py`
`KalshiCostModel`) to those fills:

| Component | Cents | Dollars |
|---|---:|---:|
| Realized P&L (as recorded, zero fees) | +770,265 | **+$7,702.65** |
| Kalshi fees on 14,775 fills (1,272,133 contracts) | −1,974,328 | **−$19,743.28** |
| **Realized P&L, net of fees** | **−1,204,063** | **≈ −$12,040** |

Per-contract: gross edge **+0.61¢**, fee **−1.55¢**, net **−0.95¢/contract**. The
strategy is fee-dominated: a high-turnover bracket churner whose gross edge is less
than half the Kalshi fee, masked by a zero-fee accounting path.

The blast radius is **every paper book** (crypto, NFL, MLB, NHL, economics, weather,
futures, options), not just crypto. Alpaca equities ($0 commission) is already correct.

## Root cause

The architecture is sound; fees are simply never threaded through. The seams:

1. `markets/paper_client.py:140` — `fee_per_contract_cents: int = 0` default (and it is a
   *flat* fee; Kalshi's is variable). Computes `Fill.fee_cents = self._fee_cents * qty`
   (line 589) and deducts from balance (line 603) — correct, but the fee is 0.
2. `cli/factory.py:~350` — constructs `PaperMarketClient` without passing any fee.
3. `monitoring/pnl_tracker.py:175` — `record_fill(..., fee_cents=0)` **already** debits
   cash, reduces realized, and accumulates `cumulative_fees_cents` (lines 205–208).
   It is simply never called with a non-zero fee.
4. `execution/live_trader.py:~2096` — calls `record_fill` from the `Order` (which has no
   fee field) without `fee_cents`.
5. `execution/live_trader.py:~706` (`_shadow_ledger_fill`) — writes `LedgerEvent` without
   `fee_cents` (schema supports it, migration 028).
6. `backtesting/walk_forward_live.py:~1140` — same omission on the backtest path.
7. `learning/paper_ledger.py:275` — fold path **already** passes `ev.fee_cents` through;
   it reproduces zero only because the events carry zero.

## Money invariant (must hold)

Per `.claude/rules/positions-ledger.md`:
`cash + open_cost_basis − realized == initial + cumulative_fees`.

`PnLTracker.record_fill` is invariant-neutral for a fee: it debits cash **and** realized
by the fee and adds it to `cumulative_fees`. The fix only has to deliver the same fee
value to all three sinks (balance, realized, ledger) from one source — the Fill.

## Decisions (operator-approved 2026-06-23)

1. **Historical handling: forward-fix + read-only re-fold report.** New fills carry fees
   going forward (live state JSON realized becomes net-of-fees from now on). A separate,
   **read-only** re-fold tool recomputes historical fees from the ledger and reports
   gross/net per book. **No live-state rewrites, no book resets, no production-ledger
   backfill** — running services are not destabilized and no kill-switch is tripped by a
   sudden restatement.
2. **Venue scope: all venues.** Kalshi (variable), Kraken (0.26%), IBKR futures
   (per-contract), Alpaca options ($0.65/contract), ForecastEx. Alpaca equities stays $0.
3. **Dashboard: net realized + explicit fees line.** Realized becomes net-of-fees
   everywhere (automatic) and the dashboard additionally surfaces `cumulative_fees_cents`
   and gross-vs-net per book.

## Approach: Fill-as-source-of-truth (chosen)

The fee is computed once by a venue `CostModel`, written into `Fill.fee_cents`, carried
on `Order.fee_cents`, and read by all three sinks. Rejected alternatives:

- **record_fill computes from cost model** — duplicates fee logic; the paper client's
  balance would not reflect the fee, drifting the invariant.
- **Fold-time only** — live state JSON stays gross, so the dashboard (which reads state)
  stays wrong; fails the "fix forward" requirement.

## Components

### 1. Unified fee model — `execution/trade_executor.py`
- Add `CostModel.fee_cents(fill_price_cents, quantity)` to the **base** class:
  `exchange_fee_cents * quantity + round(exchange_fee_pct * fill_price_cents * quantity)`.
  `KalshiCostModel.fee_cents` (variable) already overrides this.
- Add `ALPACA_OPTIONS_COSTS` (exchange_fee_cents = 65). Verify/correct
  `IBKR_FUTURES_COSTS` magnitude (a micro-future fee is not 4¢ — confirm the intended
  per-contract cents) and the Kraken pct basis (0.26% of notional = price_cents × qty).
- Extend the existing venue→CostModel resolver (`_EXCHANGE_COSTS`) so the factory can look
  up a model by exchange (and, for options vs equities on Alpaca, by product).

### 2. Paper client fee injection — `markets/paper_client.py`
- Add `fee_model: CostModel | None = None` to `__init__`.
- In `_try_fill_order`: `fee = fee_model.fee_cents(fill_price, fill_qty)` when set, else the
  existing flat `self._fee_cents * fill_qty`. Balance deduction unchanged.
- Set `order.fee_cents` (sum over the order's fills) when the order is marked filled.

### 3. Carry the fee — `markets/base.py`
- Add `fee_cents: int = 0` to `Order` (sibling of `avg_fill_price_cents` /
  `filled_quantity`). Paper client populates it; live clients populate best-effort.

### 4. Close the producer seams
- `cli/factory.py` (paper branch) → resolve venue `CostModel`, pass `fee_model=` to
  `PaperMarketClient`.
- `execution/live_trader.py:~2096` → `record_fill(..., fee_cents=order.fee_cents)`.
- `execution/live_trader.py:~706` → `LedgerEvent(..., fee_cents=order.fee_cents)`.
- `backtesting/walk_forward_live.py:~1140` → `record_fill(..., fee_cents=order.fee_cents)`.

### 5. Read-only re-fold audit — new CLI `sibyl paper fee-audit`
- Reads `paper_ledger_events` (optionally one domain), recomputes each `fill` row's fee via
  its venue `CostModel`, re-folds, and prints **gross / fees / net realized** per book.
- **Pure read**: does not write live state JSON and does not mutate production ledger rows.
- Expected output for crypto: gross +$7,702 → fees −$19,743 → **net −$12,040**.

### 6. Dashboard fees line
- `cumulative_fees_cents` already lands in the state JSON via `record_fill`;
  `monitoring/ops_dashboard.py::read_paper_states()` already reads it.
- Surface `cumulative_fees_cents` and `gross_pnl_cents` (= realized + fees) per book in
  `/api/portal/paper_trading` and `/api/portal/paper-book/summary`
  (`monitoring/portal_routes.py`).
- Add a Fees / gross-vs-net line per book to
  `monitoring/static/portal/pages/paper-trading.html`.
- All other P&L surfaces (`portfolio/nav`, `live.html`, `sibyl paper` CLI, NAV aggregation)
  auto-reflect net because they read `realized_pnl_cents` / `equity_cents`.

## Data flow (forward path)

```
PaperClient._try_fill_order
  └─ fee = fee_model.fee_cents(price, qty)   → Fill.fee_cents ; balance −= fee
       └─ order.fee_cents = Σ fills
            ├─ record_fill(..., fee_cents)   → cash− , realized− , cumulative_fees+   → state JSON
            └─ LedgerEvent(..., fee_cents)   → paper_ledger_events.fee_cents           → fold = net
                                                                                        → dashboard: net + fees
```

## Testing (TDD)

- **Unit — fee model:** base `CostModel.fee_cents` per venue (Kraken % of notional, IBKR
  flat per contract, Alpaca options 65¢, Alpaca equities 0); `KalshiCostModel` variable
  (1.75¢ at 50¢, 0.33¢ at 95¢, 0 at extreme tails).
- **Unit — paper client:** with a Kalshi `fee_model`, a fill at 50¢ × N produces the
  variable fee, deducts balance, and sets `order.fee_cents`.
- **Unit — tracker:** `record_fill` with a fee reduces realized and accumulates
  `cumulative_fees`; `check_accounting_consistency` invariant holds.
- **Integration:** a fill through `LiveTrader` lands the fee in **both** the tracker and a
  `paper_ledger_events` row; `fold_to_tracker` reproduces the same net state
  (soak-fold diff = 0).
- **Re-fold tool:** synthetic ledger → correct gross/fees/net.
- **Dashboard:** `/api/portal/paper_trading` and `paper-book/summary` return
  `cumulative_fees_cents` and `gross_pnl_cents`.

## Verification (post-implementation)

- `just pre-push` green (ruff, mypy, pytest on diff, config/OpenAPI/guard drift).
- **Read-only on gmk:** `sibyl paper fee-audit` against the real ledger confirms crypto
  ≈ −$12k; running services unaffected; dashboard shows the fees line.

## Scope guardrails (YAGNI)

- No book resets, no live-state JSON rewrites, no production-ledger fee backfill.
- No deep live-exchange order-fee plumbing beyond best-effort `Order.fee_cents`
  (live crypto is disabled; the paper path is the live path here).
- Single reviewable PR off `claude/paper-fees-2026-06-23`.

## Open implementation questions (resolve during plan/TDD)

- Exact intended cents for `IBKR_FUTURES_COSTS` / micro-future multiplier, and the Kraken
  notional basis — verify against venue docs, not the current placeholder constants.
- Whether any live client already populates a per-order fee we can reuse (best-effort).
