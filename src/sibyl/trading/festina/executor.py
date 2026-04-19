"""Festina paper-trade executor — diff target weights vs broker positions.

Pure planning layer: given target weights (from `ConvictionAllocator`),
current broker positions, current prices, total capital, and operator
verdicts, produces an `OrderPlan` of `OrderIntent` records. No I/O.
The CLI wraps this with `PublicClient.get_positions()` + preflight +
order placement + an idempotency ledger.

Design choices:

- **Pure planner / impure CLI split**. Tests can hammer the planner
  with synthetic positions/prices without mocking a broker. The CLI
  is the only thing that touches the network.
- **Verdict-aware**. Operator overrides on `festina_runs` (HOLD/WATCH/
  TRIM/EXIT) take precedence over the allocator's target weight:
    - EXIT → close position regardless of target.
    - TRIM → *actively* reduce by `trim_reduction_factor` (default 25%)
      and never buy more. Reviewer-flagged: the prior semantics
      ("cap at current_weight, no active reduce") meant TRIM was a
      no-op when the allocator already wanted less, but did nothing
      when the allocator was bullish. ADR-002 reads TRIM as "operator
      wants smaller position"; the active-reduce reading matches.
    - HOLD/WATCH → free to buy or sell toward allocator target.
  This matches ADR-002's discipline: the operator's judgment overrides
  the model's.
- **Reduce-only on sells**. Never sell more than we hold. Protects
  against accidental shorts when broker state lags or a ticker
  appears in the diff that we don't actually own (state drift).
- **Min-trade threshold**. Skip orders smaller than `min_trade_dollars`
  (default $50). Two reasons: avoid microtrades that pile commission
  cost on rebalance, and avoid the broker's "minimum order size"
  rejections. Set to 0 to disable.
- **Lot-size rounding**. Public.com supports fractional shares but
  the planner emits integer shares for the standard `place_order`
  path. Caller can request fractional via `allow_fractional=True` —
  the OrderIntent then carries a Decimal quantity.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

logger = logging.getLogger(__name__)

OrderSide = Literal["BUY", "SELL"]
OrderReason = Literal["NEW_POSITION", "INCREASE", "TRIM", "EXIT", "REBALANCE"]


@dataclass(frozen=True)
class OrderIntent:
    """A single proposed order — not yet placed.

    Quantity is `int` for whole-share orders and `Decimal` for fractional.
    The planner emits whole shares unless the caller sets
    `allow_fractional=True`, in which case fractional shares fill the
    rounding gap.
    """

    ticker: str
    side: OrderSide
    quantity: int | Decimal
    limit_price_cents: int  # current market in cents (caller may add slippage)
    reason: OrderReason
    target_weight: float
    current_weight: float
    notional_dollars: float  # signed: + for BUY, − for SELL — DEPRECATED, prefer notional_cents
    # Cents shadow of notional_dollars. Project convention is "all money in
    # cents, no floats" (CLAUDE.md); the dollar field stays for back-compat
    # with FestinaRiskGate cash_floor + CLI display formatting that already
    # treats it as float dollars. New code should consume notional_cents.
    notional_cents: int = 0


@dataclass(frozen=True)
class OrderPlan:
    """Output of `plan_orders`. Holds the orders + diagnostic counters.

    Money fields: prefer the cents fields. The dollar fields are kept
    as back-compat shadows; if a caller constructs an OrderPlan with
    only the dollar fields set, __post_init__ derives the cents
    automatically (and vice-versa). Project convention is "all money
    in cents"; the gate + executor read cents directly.
    """

    orders: list[OrderIntent]
    skipped_below_min_trade: list[str] = field(default_factory=list)
    skipped_no_price: list[str] = field(default_factory=list)
    skipped_zero_diff: list[str] = field(default_factory=list)
    total_buy_dollars: float = 0.0
    total_sell_dollars: float = 0.0
    # Cents shadows for the totals — same back-compat reason as
    # OrderIntent.notional_cents above.
    total_buy_cents: int = 0
    total_sell_cents: int = 0

    def __post_init__(self) -> None:
        # Mirror dollars↔cents in either direction so legacy callers
        # (tests, FestinaRiskGate) and new callers both work.
        if self.total_buy_cents == 0 and self.total_buy_dollars > 0:
            object.__setattr__(self, "total_buy_cents", round(self.total_buy_dollars * 100))
        elif self.total_buy_dollars == 0.0 and self.total_buy_cents > 0:
            object.__setattr__(self, "total_buy_dollars", self.total_buy_cents / 100.0)
        if self.total_sell_cents == 0 and self.total_sell_dollars > 0:
            object.__setattr__(self, "total_sell_cents", round(self.total_sell_dollars * 100))
        elif self.total_sell_dollars == 0.0 and self.total_sell_cents > 0:
            object.__setattr__(self, "total_sell_dollars", self.total_sell_cents / 100.0)


def plan_orders(
    *,
    target_weights: dict[str, float],
    current_positions: dict[str, int],
    prices_cents: dict[str, int],
    capital_dollars: float,
    verdicts: dict[str, str] | None = None,
    min_trade_dollars: float = 50.0,
    allow_fractional: bool = False,
    trim_reduction_factor: float = 0.25,
    closeout_outside_universe: bool = True,
) -> OrderPlan:
    """Compute the order plan to move from current positions to target weights.

    Args:
        target_weights: ticker → fraction of capital. From ConvictionAllocator.
        current_positions: ticker → current share count (broker truth).
        prices_cents: ticker → current price in cents (limit price for orders).
        capital_dollars: total capital being allocated (used to compute target dollars).
        verdicts: ticker → HOLD|WATCH|TRIM|EXIT. Operator overrides from
            festina_runs.operator_override. Tickers absent from the dict are
            treated as having no override (act on target_weight directly).
        min_trade_dollars: skip orders below this notional. Default $50.
        allow_fractional: when True, planner emits Decimal quantities to
            hit the target precisely. Otherwise rounds to whole shares.
        trim_reduction_factor: TRIM verdict reduces target to
            `current_weight × (1 - trim_reduction_factor)` and caps at
            that even if the allocator wants more. Default 0.25 = sell
            25% of the position. Set to 0.0 for the prior "no-buy only"
            semantics.
        closeout_outside_universe: when True (default), positions that
            are NOT in target_weights are closed via EXIT — Festina
            owns the entire portfolio. When False ("additive mode"),
            positions outside the Festina universe are left untouched
            and the planner only manages tickers that the allocator
            sized. Use False when Festina is one of multiple strategies
            sharing a brokerage account, or for a first paper run where
            you want to validate placement without disturbing existing
            positions.

    Returns:
        OrderPlan with sorted orders (sells first to free capital,
        then buys) and skip diagnostics.
    """
    verdicts = verdicts or {}
    if closeout_outside_universe:
        universe = sorted(set(target_weights) | set(current_positions))
    else:
        # Additive mode: only manage tickers the allocator targeted.
        # Existing positions outside this set are deliberately ignored.
        universe = sorted(target_weights)
    orders: list[OrderIntent] = []
    skipped_below_min: list[str] = []
    skipped_no_price: list[str] = []
    skipped_zero_diff: list[str] = []

    for ticker in universe:
        target_w = target_weights.get(ticker, 0.0)
        current_q = current_positions.get(ticker, 0)
        price_cents = prices_cents.get(ticker)
        verdict = verdicts.get(ticker)

        # EXIT verdict overrides: target = 0 regardless of allocator.
        if verdict == "EXIT":
            target_w = 0.0
        # TRIM verdict actively reduces by trim_reduction_factor and caps
        # at the reduced target. Even if the allocator says HOLD higher,
        # TRIM forces the position down. This matches ADR-002 reading of
        # TRIM as "operator wants smaller position".
        elif verdict == "TRIM" and price_cents is not None:
            current_w = (
                (current_q * price_cents / 100.0) / capital_dollars if capital_dollars else 0.0
            )
            trim_target = current_w * (1.0 - trim_reduction_factor)
            target_w = min(target_w, trim_target)

        if target_w == 0.0 and current_q == 0:
            # Nothing to do — neither held nor wanted.
            skipped_zero_diff.append(ticker)
            continue

        if price_cents is None or price_cents <= 0:
            # Can't size the order without a price. Both BUYs and SELLs
            # need this; fail closed.
            skipped_no_price.append(ticker)
            continue

        target_dollars = target_w * capital_dollars
        target_shares_raw = target_dollars / (price_cents / 100.0)
        if allow_fractional:
            target_shares: int | Decimal = Decimal(str(target_shares_raw)).quantize(
                Decimal("0.0001")
            )
        else:
            # Round toward zero — never overshoot the target. A 99.6-share
            # target becomes 99 (1 fewer name owned, not one more).
            target_shares = int(target_shares_raw)

        diff = _to_int_or_decimal(target_shares) - current_q
        if diff == 0:
            skipped_zero_diff.append(ticker)
            continue

        # Reduce-only on sells: never sell more than held.
        # Compute notional in cents first (project convention) then derive
        # the dollar shadow for back-compat consumers (FestinaRiskGate, CLI).
        if diff < 0:
            sell_qty = min(-diff, current_q)
            if sell_qty <= 0:
                skipped_zero_diff.append(ticker)
                continue
            quantity: int | Decimal = sell_qty
            side: OrderSide = "SELL"
            notional_cents_signed = -int(sell_qty) * price_cents
            reason: OrderReason = "EXIT" if target_w == 0.0 else "TRIM"
        else:
            quantity = diff
            side = "BUY"
            notional_cents_signed = int(diff) * price_cents
            reason = "NEW_POSITION" if current_q == 0 else "INCREASE"

        notional = notional_cents_signed / 100.0  # dollar shadow

        if abs(notional) < min_trade_dollars:
            skipped_below_min.append(ticker)
            continue

        current_w = (current_q * price_cents / 100.0) / capital_dollars if capital_dollars else 0.0
        orders.append(
            OrderIntent(
                ticker=ticker,
                side=side,
                quantity=quantity,
                limit_price_cents=price_cents,
                reason=reason,
                target_weight=target_w,
                current_weight=current_w,
                notional_dollars=notional,
                notional_cents=notional_cents_signed,
            )
        )

    # Sells first to free capital before buys hit the broker.
    orders.sort(key=lambda o: (0 if o.side == "SELL" else 1, o.ticker))

    total_buy_cents = sum(o.notional_cents for o in orders if o.side == "BUY")
    total_sell_cents = sum(-o.notional_cents for o in orders if o.side == "SELL")

    return OrderPlan(
        orders=orders,
        skipped_below_min_trade=skipped_below_min,
        skipped_no_price=skipped_no_price,
        skipped_zero_diff=skipped_zero_diff,
        total_buy_dollars=total_buy_cents / 100.0,
        total_sell_dollars=total_sell_cents / 100.0,
        total_buy_cents=total_buy_cents,
        total_sell_cents=total_sell_cents,
    )


def idempotency_key(
    run_id: int,
    ticker: str,
    side: OrderSide,
    override_hash: str = "",
) -> str:
    """Stable key for the order ledger.

    Includes side because (run_id, ticker) can produce one BUY *or* one
    SELL but never both — including side in the key documents that
    invariant and makes accidental double-sided plans loud.

    `override_hash` (from `make_override_hash`) is folded in so that a
    re-run after the operator changes their override fires fresh order
    intents instead of silently skipping them. Empty string is the
    "no-override" sentinel — same key shape as before this change for
    runs without operator overrides.
    """
    if override_hash:
        return f"festina:run={run_id}:{ticker}:{side}:ov={override_hash}"
    return f"festina:run={run_id}:{ticker}:{side}"


def make_override_hash(operator_override: dict[str, str] | None) -> str:
    """Hash the operator_override dict into a short stable token.

    Used by `idempotency_key` so a changed override produces a different
    ledger key. None or empty dict → "" (no-override sentinel).

    `sort_keys=True` is required: dict iteration order is insertion-order
    in Python 3.7+, but JSONB round-trips through psycopg2 + Postgres
    can re-order keys. Sorting normalizes both sides.
    """
    if not operator_override:
        return ""
    serialized = json.dumps(operator_override, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:12]


def _to_int_or_decimal(x: int | Decimal) -> int | Decimal:
    """Pass-through that helps mypy narrow the union. Just `x`."""
    return x
