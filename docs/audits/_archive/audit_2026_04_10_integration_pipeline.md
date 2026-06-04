# Sibyl Comprehensive Audit — Integration Pipeline & Seam Analysis
**Date:** 2026-04-10
**Reviewer:** Claude Opus 4.6 Code Review Agent
**Scope:** trading/ (44 files), risk/ (16 files), execution/ (46 files), monitoring/ (36 files), learning/ (69 files), exchanges/ (29 files), markets/ (4 files) — ~81K LOC

---

## CRITICAL FINANCIAL ISSUES (Confidence ≥ 88)

### CRITICAL-I1: Equity P&L Uses Prediction Market Formula (pnl_tracker.py:154)
- **Confidence:** 95%
- **Issue:** `record_fill()` computes exit price as `100 - price_cents` for ALL fills, including BUY/SELL equity fills from Alpaca/Kraken/Public/IBKR. The `100 - price` formula is specific to prediction market YES/NO contracts.
- **Impact:** Every closed equity position has P&L calculated as `(100 - sell_price - buy_entry) * qty` instead of `(sell_price - buy_entry) * qty`. Kill switch, drawdown monitor, and all P&L tracking are fed garbage numbers for equities.
- **Fix:** Add branch: if `pos.side in (Side.BUY, Side.SELL)`, use `exit_price = price_cents` directly.

### CRITICAL-I2: Reconciler.run() Called with Non-Existent Parameter (live_trader.py:1074)
- **Confidence:** 95%
- **Issue:** `Reconciler.run()` is called with `max_fix_quantity=max_fix_qty`, but `run()` only accepts `auto_fix` and `timeout_seconds`. This raises `TypeError` every reconciliation cycle.
- **Impact:** Reconciliation silently fails on every cycle. Position drift and missing fills go undetected.
- **Fix:** Either add `max_fix_quantity` param to `Reconciler.run()` or remove the kwarg from call site.

### CRITICAL-I3: position_limits.py `reduced` Flag Always False (line 488)
- **Confidence:** 100%
- **Issue:** `reduced=signal.quantity != signal.quantity` is always `False`. Expiry-concentration size reductions are invisible to monitoring.
- **Impact:** The `reduced` flag and `_total_reduced` stat are wrong whenever the expiry-concentration path reduces quantity.
- **Fix:** Change to `reduced=signal.quantity != original_quantity`.

### CRITICAL-I4: PgEventBus Uses Publisher Connection from Listener Thread (pg_event_bus.py:277)
- **Confidence:** 100%
- **Issue:** `_on_notify()` is called from the background `_PgListener` thread but reads from `self._publisher_conn`, which is a psycopg2 connection created on the main thread. psycopg2 connections are NOT thread-safe.
- **Impact:** Under load, concurrent cursor use corrupts the publisher connection, causing `_pg_available = False`. Cross-process settlement delivery silently reverts to in-memory-only mode.
- **Fix:** Create a dedicated SELECT connection for the listener thread, separate from `_publisher_conn`.

### CRITICAL-I5: IBKR place_order() Crashes on order.metadata AttributeError (ibkr/client.py:219)
- **Confidence:** 90%
- **Issue:** Code tries to set `order.metadata["decision_price_cents"]` but `Order` dataclass has no `metadata` field.
- **Impact:** Every IBKR order placement crashes with `AttributeError`.
- **Fix:** Remove decision price injection or add `metadata: dict = field(default_factory=dict)` to Order.

### CRITICAL-I6: IBKR ForecastEx Position Price Conversion Typo (ibkr/client.py:357)
- **Confidence:** 88%
- **Issue:** Checks `exchange == "FORECASTX"` instead of `"FORECASTEX"`. All ForecastEx positions parsed as equity with wrong price conversion (×100 instead of ×10000).
- **Impact:** Wildly inflated ForecastEx position values corrupt exposure calculations in PositionLimitChecker.
- **Fix:** Change `"FORECASTX"` to `"FORECASTEX"`.

---

## HIGH ISSUES

### HIGH-I1: Kill Switch Cancel Returns 0 on IBKR (ibkr/client.py:500-506)
- `cancel_all_orders()` calls `reqGlobalCancel()` and returns `0`. No verification that cancellations landed. Trading log shows "Cancelled 0 orders" misleading operator.

### HIGH-I2: Exchange Errors Don't Inherit MarketError (kraken/alpaca/ibkr clients)
- Kraken/Alpaca/IBKR errors use `Exception` or library-specific types, not `MarketError`. `getattr(exc, "transient", False)` defaults to `False`, meaning ALL exchange errors trigger kill switch error counter as non-transient.
- **Impact:** Kraken rate limit (expected transient) could trigger kill switch after 10 occurrences.

### HIGH-I3: Signal Mutated Post-Risk-Check (live_trader.py:738-811)
- After `check_signal()` approves, `signal.metadata` is mutated (execution_style = "maker"). Risk was checked for taker semantics; executor receives maker semantics. Position limits may have assumed immediate fill.

### HIGH-I4: Transient Error Counter Reset on Non-Transient Error (live_trader.py:380-388)
- A non-transient exception resets `_transient_errors = 0`, losing accumulated transient error tracking. Slow bleed via intermittent errors evades max_transient_errors check.

### HIGH-I5: Startup Replay Can Destabilize Calibration (pg_event_bus.py:211-217)
- `_replay_recent()` replays up to 24h of events at startup. Mass model re-updates before trading begins can destabilize calibration state and trigger false ADWIN drift alerts.

### HIGH-I6: Paper Client Wrong Prices for Equity Orders (paper_client.py:437-506)
- `_try_fill_order()` treats non-YES orders as NO, computing `fill_price = 100 - market.best_bid_cents` for BUY orders. Completely wrong for equities.

### HIGH-I7: Kill Switch Trigger Reason Overwritten by Flash Crash (risk_manager.py:326-347)
- If kill switch already triggered (e.g., daily_loss), flash crash detector calls `manual_trigger("flash_crash")` which overwrites the original trigger reason. Audit trail corrupted.

---

## SEAM ANALYSIS

### SEAM 1: Strategy → Risk Manager — SOLID (minor fragility)
- Signal dataclass is the well-defined contract. Consistent across 10+ strategy types.
- Fragility: nested mutable objects in signal.metadata shared via shallow copy.

### SEAM 2: Risk Manager → Trade Executor — FRAGILE
- Approved signal mutated post-risk-check (maker/taker injection).
- No atomicity between risk check and order submission.

### SEAM 3: Trade Executor → Exchange — FRAGILE
- IBKR crashes on place_order() (metadata AttributeError).
- IBKR cancel_all returns 0 always (fire-and-forget).
- Exchange errors not inheriting MarketError → wrong transient classification.

### SEAM 4: Exchange → Monitoring — FRAGILE
- PnL tracker uses prediction market formula for equity fills.
- Fill dedup key design is functional but complex.

### SEAM 5: Settlement → Learning — FRAGILE
- PgEventBus thread-safety violation on publisher connection.
- Startup replay can overwhelm subscribers.
- Retry queue ordering not guaranteed.

### SEAM 6: Config → All Modules — SOLID (one gap)
- Config flows correctly through TOML. Minor gap: domain field undeclared on TraderConfig.

### SEAM 7: IPC — FRAGILE
- PgEventBus thread-safety (covered above).
- File-based IPC to OCaml has no locking protocol for concurrent reads/writes.
