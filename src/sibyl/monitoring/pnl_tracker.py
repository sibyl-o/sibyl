"""
Real-time P&L tracking for prediction market trading.

Aggregates realized and unrealized P&L from fills, positions, and
settlements. Uses FIFO matching for realized P&L on closing fills.

All monetary values are in cents to match the rest of the system.

Usage:
    from sibyl.monitoring.pnl_tracker import PnLTracker, PnLConfig

    tracker = PnLTracker(initial_equity_cents=100_000)
    tracker.record_fill("KXNFL-KC", Side.YES, 62, 10)   # Buy 10 @ 62¢
    tracker.record_fill("KXNFL-KC", Side.NO, 30, 10)     # Close: NO@30 → YES=70¢
    print(tracker.realized_pnl_cents)  # +80¢ profit (70-62)*10
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Position, Side

logger = logging.getLogger(__name__)


def paper_state_residual_cents(state: dict) -> int | None:
    """Accounting residual for a persisted ``paper_<domain>_state.json`` dict.

    Computes the same invariant as :meth:`PnLTracker.check_accounting_consistency`
    but straight from a serialized state dict, so an operator tool can audit a
    book on disk without instantiating a tracker::

        residual = (cash + open_cost_basis - realized) - initial

    ``open_cost_basis`` is summed from each open position's ``fills_fifo``
    (``[[price, qty], ...]``). Returns ``None`` when the state lacks the
    fields needed to compute it (e.g. the equities Alpaca snapshot, which
    stores no ``fills_fifo``) — callers should treat ``None`` as "not
    checkable from this schema" rather than "balanced".
    """
    try:
        cash = int(state["cash_cents"])
        realized = int(state["realized_pnl_cents"])
        initial = int(state["initial_equity_cents"])
    except (KeyError, TypeError, ValueError):
        return None
    positions = state.get("positions")
    if not isinstance(positions, dict):
        return None
    open_basis = 0
    for pos in positions.values():
        if not isinstance(pos, dict):
            return None
        fifo = pos.get("fills_fifo")
        if not isinstance(fifo, list):
            # Schema without per-lot fills (e.g. Alpaca snapshot) — not checkable.
            return None
        # A SHORT (SELL) credited cash on open, so its basis is NEGATIVE — mirror
        # open_cost_basis_cents() or this disk-state check (sibyl paper reconcile)
        # false-alarms 2×notional on every open futures short.
        short = str(pos.get("side", "")).lower() == "sell"
        for lot in fifo:
            try:
                price, qty = int(lot[0]), int(lot[1])
            except (TypeError, ValueError, IndexError):
                return None
            open_basis += -(price * qty) if short else price * qty
    return (cash + open_basis - realized) - initial


@dataclass
class PnLConfig:
    """Configuration for P&L tracking."""

    snapshot_interval_seconds: int = 60


@dataclass
class _PositionState:
    """Internal FIFO position state for a single contract.

    Tracks the side we're holding, total quantity, and a FIFO queue
    of (price_cents, quantity) tuples for realized P&L matching.
    """

    side: Side
    quantity: int
    fills_fifo: deque[tuple[int, int]] = field(default_factory=deque)


class PnLTracker:
    """Real-time P&L aggregation from fills, positions, and settlements.

    Tracks:
    - Cash balance (reduced by buys, increased by sells)
    - Per-contract FIFO position state for realized P&L
    - Unrealized P&L from open positions at current prices
    - Daily P&L with new_trading_day() resets
    - Trade count and win rate
    """

    def __init__(
        self,
        initial_equity_cents: int,
        config: PnLConfig | None = None,
        *,
        log_flips: bool = True,
    ):
        self.config = config or PnLConfig()
        # Replay/fold trackers (ADR-013 shadow verify) set log_flips=False so
        # historical position-flips don't re-log a warning wall on every boot —
        # which drowned out the one LIVE flip that mattered (2026-07-11 crypto
        # phantom-residual incident). Live trackers keep the loud default.
        self._log_flips = log_flips

        # Cash tracking
        self._initial_equity_cents = initial_equity_cents
        self._cash_cents = initial_equity_cents

        # Per-contract FIFO position state
        self._positions: dict[str, _PositionState] = {}

        # Realized P&L
        self._realized_pnl_cents = 0

        # Cumulative fees charged across all fills. Tracked so the
        # accounting-consistency invariant (check_accounting_consistency)
        # can account for fees, which are the one legitimate way cash
        # leaves the book without a position-basis offset.
        self._cumulative_fees_cents = 0

        # Unrealized P&L (updated externally via update_positions)
        self._unrealized_pnl_cents = 0

        # Per-position last mark (per-unit, cents), captured during
        # mark-to-market so save_checkpoint can persist it → the positions
        # ledger shows market VALUE, not just cost basis (paper-MTM gap).
        self._position_marks: dict[str, int] = {}

        # Daily tracking
        self._day_start_equity_cents = initial_equity_cents

        # Trade stats (a "trade" = a closing fill that realizes P&L)
        self._trade_count = 0
        self._winning_trades = 0

        # PnL history for Sharpe/Sortino (snapshots appended on checkpoint save)
        self._pnl_history: list[dict] = []
        self._start_time: str = datetime.now(UTC).isoformat()

        # Position flip tracking — callers (e.g., LiveTrader) can check and alert
        self.position_flips: list[dict] = []

        # Auxiliary state (populated by from_checkpoint for factory handoff)
        self._auxiliary: dict = {"kill_switch": None, "drawdown": None}

        # Keys of the keyed adjustments / bankroll re-seeds already applied
        # (record_adjustment(key=...), record_bankroll_reseed). Persisted.
        self._applied_adjustment_keys: set[str] = set()

    # ------------------------------------------------------------------
    # Core API
    # ------------------------------------------------------------------

    def _apply_open_cash(self, side: Side, price_cents: int, quantity: int) -> None:
        """Cash effect of an OPENING fill.

        A SELL opens a SHORT and RECEIVES the proceeds (cash +=); a BUY (long) or a
        YES/NO (binary) open PAYS the premium (cash -=). Without the short crediting
        cash, a short's cash + realized came out sign-flipped — a profitable futures
        short booked as a loss (the TSMOM book shorts downtrends, so this was its
        realized P&L inverted).
        """
        amount = price_cents * quantity
        if side == Side.SELL:
            self._cash_cents += amount
        else:
            self._cash_cents -= amount

    def record_fill(
        self,
        contract_id: str,
        side: Side,
        price_cents: int,
        quantity: int,
        fee_cents: int = 0,
    ) -> None:
        """Record a fill and update cash and realized P&L.

        Buy YES: cash decreases by price × qty.
        Close YES (sell via buying NO): FIFO match against open YES fills,
        compute realized P&L as (100 - entry - (100 - exit)) × qty per lot.

        In Kalshi's model, buying YES at 62 and selling at 70 means:
        - Entry cost: 62 × qty
        - Exit proceeds: 70 × qty (you sell your YES contracts)
        - P&L = (70 - 62) × qty = 8 × qty

        ``fee_cents`` is the exchange fee charged on THIS fill. A fee is an
        immediate realized cost regardless of whether the fill opens or
        closes, so it debits cash AND reduces realized P&L — keeping
        ``total_equity_cents`` (init+realized+unrealized) net-of-fees and
        preserving the accounting invariant (see
        :meth:`check_accounting_consistency`). Defaults to 0 (MEDIUM-4: the
        paper client charges a fee per fill but historically didn't pass it
        here, so a non-zero paper fee would have made the tracker's cash
        drift above the broker's — dormant at the fee=0 default, closed
        structurally here).
        """
        if fee_cents:
            self._cash_cents -= fee_cents
            self._realized_pnl_cents -= fee_cents
            self._cumulative_fees_cents += fee_cents
        pos = self._positions.get(contract_id)

        if pos is None or pos.quantity == 0:
            # New position — opening fill
            self._apply_open_cash(side, price_cents, quantity)
            self._positions[contract_id] = _PositionState(
                side=side,
                quantity=quantity,
                fills_fifo=deque([(price_cents, quantity)]),
            )
            return

        if pos.side == side:
            # Adding to existing position (same side)
            self._apply_open_cash(side, price_cents, quantity)
            pos.quantity += quantity
            pos.fills_fifo.append((price_cents, quantity))
            return

        # Closing fill (opposite side) — FIFO matching.
        # (The fee, if any, was already debited from cash and netted out of
        # realized P&L above — it applies to opens and closes alike.)
        remaining = quantity

        # Determine if this is equity/spot (BUY/SELL) vs prediction market (YES/NO)
        is_equity = pos.side in (Side.BUY, Side.SELL)

        # First, match against existing FIFO queue
        while remaining > 0 and pos.fills_fifo:
            entry_price, entry_qty = pos.fills_fifo[0]

            matched = min(remaining, entry_qty)

            if is_equity:
                # Equity/spot: exit price IS the fill price directly.
                # BUY@180, SELL@185 → P&L = (185 - 180) * qty
                exit_price = price_cents
            else:
                # Prediction market: YES + NO = 100¢ always.
                # Buying the opposite side at `price_cents` means our
                # held side is worth (100 - price_cents).
                # E.g. held YES@20¢, buy NO@86¢ → YES now worth 14¢.
                exit_price = 100 - price_cents
            if pos.side == Side.SELL:
                # Closing a SHORT: profit = entry - exit (gain when buying back
                # lower); you PAY to buy back, so cash decreases. Without this a
                # profitable short's realized came out negative (sign-flipped).
                pnl = (entry_price - exit_price) * matched
                self._cash_cents -= exit_price * matched
            else:
                pnl = (exit_price - entry_price) * matched
                self._cash_cents += exit_price * matched  # Proceeds from closing
            self._realized_pnl_cents += pnl

            self._trade_count += 1
            if pnl > 0:
                self._winning_trades += 1

            remaining -= matched
            if matched == entry_qty:
                pos.fills_fifo.popleft()
            else:
                pos.fills_fifo[0] = (entry_price, entry_qty - matched)

        pos.quantity -= quantity - remaining  # Reduce by what we matched

        # If we still have remaining, we flipped sides
        if remaining > 0:
            _flip_log = logger.warning if getattr(self, "_log_flips", True) else logger.debug
            _flip_log(
                "Position flip on %s: closing %d but had %d, flipping to %s with %d residual",
                contract_id,
                quantity,
                quantity - remaining,
                side.value,
                remaining,
            )
            self.position_flips.append(
                {
                    "contract_id": contract_id,
                    "side": side.value,
                    "expected_qty": quantity - remaining,
                    "actual_qty": quantity,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            self._apply_open_cash(side, price_cents, remaining)
            pos.side = side
            pos.quantity = remaining
            pos.fills_fifo = deque([(price_cents, remaining)])
        elif pos.quantity <= 0:
            pos.quantity = 0
            pos.fills_fifo.clear()

    def update_positions(
        self,
        positions: list[Position],
        market_prices: dict[str, int],
    ) -> None:
        """Recompute unrealized P&L from external Position objects and market prices."""
        total_unrealized = 0
        for position in positions:
            price = market_prices.get(position.contract_id)
            if price is not None:
                total_unrealized += position.unrealized_pnl_cents(price)
        self._unrealized_pnl_cents = total_unrealized

    def update_unrealized_from_market(
        self,
        market_prices: dict[str, int],
    ) -> None:
        """Recompute unrealized P&L from internal position state and market prices.

        Uses the FIFO position tracker to compute mark-to-market P&L
        without requiring external Position objects.  Suitable for use
        in the trading loop where we already have market data.

        For equities (BUY/SELL): unrealized = (mark - entry) * qty for BUY,
                                               (entry - mark) * qty for SELL (short)
        For YES positions: unrealized = (yes_price - entry) * qty per lot
        For NO positions: unrealized = ((100 - yes_price) - entry) * qty per lot
        (market_prices contains YES prices; NO value = 100 - YES)
        """
        total = 0
        for cid, pos in self._positions.items():
            if pos.quantity <= 0:
                continue
            price = market_prices.get(cid)
            if price is None:
                logger.warning(
                    "Mark-to-market: no price for %s (%s %d qty), skipping",
                    cid,
                    pos.side.value,
                    pos.quantity,
                )
                continue
            is_equity = pos.side in (Side.BUY, Side.SELL)
            # Per-unit mark for the ledger: YES/equity mark at the quoted price;
            # a NO contract is worth (100 − YES). Persisted by save_checkpoint so
            # the Positions page can show market value, not just cost basis.
            self._position_marks[cid] = (100 - price) if pos.side == Side.NO else price
            for entry_price, lot_qty in pos.fills_fifo:
                if is_equity:
                    if pos.side == Side.BUY:
                        total += (price - entry_price) * lot_qty
                    else:  # Side.SELL (short)
                        total += (entry_price - price) * lot_qty
                elif pos.side == Side.YES:
                    total += (price - entry_price) * lot_qty
                else:  # Side.NO
                    # market_prices has YES prices; convert to NO price
                    total += ((100 - price) - entry_price) * lot_qty
        self._unrealized_pnl_cents = total

    def record_adjustment(self, realized_pnl_cents: int, *, key: str | None = None) -> bool:
        """Book a realized-P&L adjustment that has no per-lot fill detail.

        For books that realize P&L without a FIFO fill stream the tracker can
        reconstruct — e.g. the equities Alpaca notional-order book (ADR-013
        phase 3, ``adjustment`` ledger events). Moves both cash and realized by
        the same amount so the accounting invariant
        (``cash + open_cost_basis - realized == initial``) is preserved: the
        realized gain is also cash in hand, and there is no open basis to
        change.

        ``key`` makes the adjustment idempotent: a key this tracker has already
        applied books nothing and returns False. The applied keys are persisted in
        the checkpoint, so an operator tool that restates a checkpoint (#2358) can be
        re-run after a partial apply without booking any adjustment twice. It is the
        checkpoint's half of a two-store idempotency whose ledger half is the
        ``(domain, account, idempotency_key)`` unique constraint.
        """
        if key is not None:
            if key in self._applied_adjustment_keys:
                return False
            self._applied_adjustment_keys.add(key)
        self._cash_cents += realized_pnl_cents
        self._realized_pnl_cents += realized_pnl_cents
        return True

    def record_bankroll_reseed(self, amount_cents: int, *, key: str) -> bool:
        """Deposit (``amount_cents > 0``) or withdraw (``< 0``) bankroll. Not P&L.

        Moves the initial equity and cash by the same amount and leaves realized
        alone, so realized stays the book's true trading P&L and the accounting
        invariant (``cash + open_cost_basis - realized == initial``) is untouched.
        Equity moves by the amount, because equity is initial + realized +
        unrealized. This is the re-seed an operator applies to a paper book (#2358,
        ruling A2): an operator action, never a trading path.

        Keyed like :meth:`record_adjustment`: a key already applied moves nothing and
        returns False. The ledger's record of it is an ``adjustment`` row with no
        realized P&L, which the fold ignores, so a fold from the NEW initial equity
        reproduces this tracker.
        """
        if key in self._applied_adjustment_keys:
            return False
        self._applied_adjustment_keys.add(key)
        self._initial_equity_cents += amount_cents
        self._cash_cents += amount_cents
        return True

    @property
    def applied_adjustment_keys(self) -> frozenset[str]:
        """The keys of every keyed adjustment and bankroll re-seed applied to this book."""
        return frozenset(self._applied_adjustment_keys)

    def record_mtm(self, daily_pnl_cents: int) -> None:
        """Book a daily mark-to-market variation (futures, ADR-013 A2).

        Futures realize P&L by daily variation margin, not binary settlement:
        ``daily_pnl = (settle - prior) * qty * multiplier`` is transferred in
        cash each session (``MarkToMarketSettler``). Like ``record_adjustment``
        this moves cash and realized by the same amount, preserving the
        accounting invariant — the variation margin is realized cash with no
        open-basis change. Distinct method (vs ``record_adjustment``) so the
        fold can map ``mtm`` events explicitly and the semantics stay legible.
        """
        self._cash_cents += daily_pnl_cents
        self._realized_pnl_cents += daily_pnl_cents

    def record_settlement(
        self,
        contract_id: str,
        outcome_yes: bool,
        quantity: int,
        avg_entry_cents: int,
        *,
        cost_basis_cents: int | None = None,
    ) -> None:
        """Record contract settlement.

        A settled binary contract pays ``100 × qty`` to the winner and ``0`` to
        the loser, so realized = payout − cost_basis. ``cost_basis_cents`` is the
        EXACT total cost (Σ price×qty over the FIFO lots); when provided
        (``settle_contract`` always passes it) realized is booked exactly.

        When omitted (legacy direct callers), it falls back to
        ``avg_entry_cents × quantity`` — but ``avg_entry_cents`` is a *rounded*
        per-unit entry, so on multi-lot positions ``round(C/qty)×qty ≠ C`` and
        realized is mis-booked by up to ``qty/2`` cents per settlement. That
        residual is exactly the accounting drift ``check_accounting_consistency``
        flags (economics had accumulated +$5004 from it). Cash was always exact
        — payout is rounding-free — so only realized drifted.

        Prediction-market only — equities don't settle this way, they close via SELL.
        """
        pos = self._positions.get(contract_id)
        if pos is not None and pos.side in (Side.BUY, Side.SELL):
            # The predicate is DIRECTIONAL (BUY/SELL), not "equity". Futures
            # match it identically, and the old wording claimed otherwise --
            # which is how three replayed VXQ26 (a VIX future) settlements in
            # the FUTURES book got read as "a futures contract contaminating an
            # equities book" during a 2026-08-29 investigation. The message now
            # names the real predicate.
            #
            # Severity tracks CONSEQUENCE. A settlement carrying no quantity and
            # no cost basis cannot move realized or cash, so booking it would be
            # a no-op; those exist in append-only ledgers and REPLAY FOREVER, so
            # logging them at ERROR every fold is how an operator learns to
            # ignore ERROR. One that WOULD have moved money is a real caller bug
            # and stays loud.
            harmless = quantity == 0 and not cost_basis_cents and not avg_entry_cents
            (logger.debug if harmless else logger.error)(
                "record_settlement called on DIRECTIONAL position %s (side=%s) — "
                "equities and futures do not settle like binary contracts; close "
                "via record_fill instead%s",
                contract_id,
                pos.side.value,
                " [no-op: zero quantity and zero basis]" if harmless else "",
            )
            return

        cost = cost_basis_cents if cost_basis_cents is not None else avg_entry_cents * quantity
        payout = 100 * quantity if outcome_yes else 0
        pnl = payout - cost

        self._realized_pnl_cents += pnl
        self._cash_cents += payout  # winner collects 100×qty, loser collects 0

        self._trade_count += 1
        if pnl > 0:
            self._winning_trades += 1

        # Remove position state
        if contract_id in self._positions:
            del self._positions[contract_id]

    def close_position_at(self, contract_id: str, price_cents: int) -> int | None:
        """Close an open equity/futures position at ``price_cents`` via the FIFO close.

        Futures settle to a PRICE, not a binary 0/100¢ payout — this is how an expired
        futures position resolves. ``record_settlement`` deliberately rejects BUY/SELL,
        so the binary settle path would leave a futures position open (drift at expiry).
        Realizes (settle - entry)*qty for a long / (entry - settle)*qty for a short (the
        short side corrected in #1017). Returns the realized P&L booked, or None if there
        is no open BUY/SELL position.
        """
        pos = self._positions.get(contract_id)
        if pos is None or pos.quantity <= 0 or pos.side not in (Side.BUY, Side.SELL):
            return None
        before = self._realized_pnl_cents
        close_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        self.record_fill(contract_id, close_side, price_cents, pos.quantity)
        return self._realized_pnl_cents - before

    def new_trading_day(self) -> None:
        """Reset daily tracking. Call at start of each trading session."""
        self._day_start_equity_cents = self.total_equity_cents

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def total_equity_cents(self) -> int:
        """Total equity = initial capital + realized P&L + unrealized P&L.

        Using this formula instead of cash + unrealized because cash
        decreases on buys while unrealized only captures the *change*
        in position value. The initial+realized+unrealized formula
        produces correct equity even when unrealized hasn't been
        refreshed (defaults to 0 = break-even on open positions).
        """
        return self._initial_equity_cents + self._realized_pnl_cents + self._unrealized_pnl_cents

    @property
    def realized_pnl_cents(self) -> int:
        """Total realized P&L from closed trades."""
        return self._realized_pnl_cents

    @property
    def unrealized_pnl_cents(self) -> int:
        """Unrealized P&L from open positions at current prices."""
        return self._unrealized_pnl_cents

    @property
    def daily_pnl_cents(self) -> int:
        """P&L since the start of the current trading day."""
        return self.total_equity_cents - self._day_start_equity_cents

    @property
    def trade_count(self) -> int:
        """Number of completed (closed) trades."""
        return self._trade_count

    @property
    def win_rate(self) -> float:
        """Win rate of completed trades (0.0 to 1.0)."""
        if self._trade_count == 0:
            return 0.0
        return self._winning_trades / self._trade_count

    # ------------------------------------------------------------------
    # Accounting self-consistency (the audit's "loud-failure backstop")
    # ------------------------------------------------------------------

    def position_fill_lots(self, contract_id: str) -> list[tuple[int, int]]:
        """Open FIFO fill lots as ``(price_cents, quantity)`` tuples ([] if flat).

        Read-only. The settle path reads this BEFORE ``settle_contract`` so the
        published SettlementEvent can carry a MEASURED per-lot entry fee rather
        than a fee derived from the decision-time signal price (WS-3 panel F1:
        a position accumulated across fills at different prices would otherwise
        be fee'd as if the whole position filled at the last signal price).
        Per-lot ceil can only over-charge relative to Kalshi's per-order ceil
        when one order partial-fills into several lots — the conservative
        direction for a promotion gate.
        """
        pos = self._positions.get(contract_id)
        if pos is None:
            return []
        return list(pos.fills_fifo)

    def position_quantity(self, contract_id: str) -> int:
        """Open quantity held for ``contract_id`` (0 if flat). Read-only.

        Long (BUY) / YES / NO lots return a positive open qty; a SHORT (SELL)
        open also returns its positive qty (the side is :meth:`position_side`).
        Used by the festina sleeve reconciler to clamp a reduce-only SELL to the
        held long so a corrupt fill can't silently open a synthetic short.
        """
        pos = self._positions.get(contract_id)
        return pos.quantity if pos is not None else 0

    def open_contract_ids(self) -> list[str]:
        """Contract ids with a non-zero open position (for mark-to-market)."""
        return [cid for cid, pos in self._positions.items() if pos.quantity > 0]

    def open_cost_basis_cents(self) -> int:
        """Net cash moved into open positions (Σ ± entry_price × qty).

        For a long (BUY) or a prediction-market (YES/NO) lot this is the cash that
        LEFT the book to open it (positive). A SHORT (SELL) lot instead CREDITED the
        book with its proceeds on open, so its basis is NEGATIVE — that sign keeps the
        ``cash + open_cost_basis - realized == initial`` identity exact while a short is
        open (otherwise the residual is 2×notional and false-trips reconciliation).
        """
        total = 0
        for pos in self._positions.values():
            if pos.quantity <= 0:
                continue
            lot_cost = sum(price * qty for price, qty in pos.fills_fifo)
            total += -lot_cost if pos.side == Side.SELL else lot_cost
        return total

    def check_accounting_consistency(self, *, tolerance_cents: int = 0) -> tuple[bool, int]:
        """Verify the tracker's books balance; return ``(ok, residual)``.

        Every cash movement preserves one integer identity::

            cash + open_cost_basis - realized == initial

        Opening a position moves cash → basis (no change to the identity).
        Closing moves basis → cash and books the difference as realized — the
        terms cancel. Fees reduce both cash and realized in lockstep, so they
        cancel too. The residual is therefore the signature of the audit's
        entire bug class: a store mutated without its counterpart (e.g. a
        settlement that credited cash but not realized, or vice-versa).

        ``residual = (cash + open_cost_basis - realized) - initial``. ``ok``
        is ``True`` when ``abs(residual) <= tolerance_cents``. The default of 0
        is now exact for fee-free books: ``settle_contract`` books realized from
        the EXACT cost basis (it passes ``cost_basis_cents`` to
        ``record_settlement``), so the former ≤qty/2¢-per-multi-lot-settlement
        rounding drift is gone (it had silently accumulated to +$5004 on the
        economics book). A small tolerance is only needed for legacy direct
        ``record_settlement(avg_entry_cents=...)`` callers that omit the cost
        basis. This is a pure read — never mutates state, never a hard assert on
        the trader hot path; callers log a warning or raise a soft alert.
        """
        residual = (
            self._cash_cents + self.open_cost_basis_cents() - self._realized_pnl_cents
        ) - self._initial_equity_cents
        return abs(residual) <= tolerance_cents, residual

    # ------------------------------------------------------------------
    # Position queries
    # ------------------------------------------------------------------

    @property
    def open_position_ids(self) -> set[str]:
        """Contract IDs for all open positions."""
        return {cid for cid, pos in self._positions.items() if pos.quantity > 0}

    @property
    def open_positions(self) -> list[Position]:
        """Snapshot of currently-open positions as ``Position`` dataclasses.

        Used by :class:`sibyl.execution.reconciliation.Reconciler` to compare
        local state against the broker on each cycle. Without this, the
        reconciler's ``_local_positions`` stays at whatever was injected at
        construction (typically empty), the broker side reports its actual
        positions, and every cycle emits N "Missing position" critical
        discrepancies → kill switch trips on 3 consecutive rounds. Mirrors
        the existing ``balance_cents`` refresh in
        ``LiveTrader._reconcile_loop`` for the same reason.

        ``avg_entry_cents`` is computed from the volume-weighted average of
        the FIFO fills queue. The reconciler doesn't read this field today
        (it only compares ``contract_id`` / ``side`` / ``quantity``) but
        having it accurate keeps the snapshot useful for other consumers.
        """
        out: list[Position] = []
        for cid, pos in self._positions.items():
            if pos.quantity <= 0:
                continue
            total_cost = sum(price * qty for price, qty in pos.fills_fifo)
            total_qty = sum(qty for _, qty in pos.fills_fifo)
            avg_entry = total_cost // total_qty if total_qty > 0 else 0
            out.append(
                Position(
                    contract_id=cid,
                    side=pos.side,
                    quantity=pos.quantity,
                    avg_entry_cents=avg_entry,
                )
            )
        return out

    def adopt_position(self, position: Position) -> None:
        """Adopt a position from an external source of truth (e.g. broker).

        Audit 2026-05-21 AU-FOLLOWUP-2: when the reconciler detects a
        "Missing position" critical discrepancy (exchange has position,
        local does not), the auto_fix path calls this to bring local
        state in line with broker truth.

        Semantics:
            - **Does NOT touch cash.** The cash was spent at some earlier
              point (otherwise the broker wouldn't credit the position).
              The cash side of the divergence is a separate _check_balance
              discrepancy with its own auto-fix path.
            - Replaces any existing _PositionState for ``contract_id`` —
              the broker view wins. Mid-flight FIFO state for that
              contract is lost; this is intentional (we're declaring
              broker-as-source-of-truth).
            - Synthetic FIFO seed: a single (avg_entry_cents, quantity)
              tuple. Subsequent partial closes will realize P&L against
              this synthetic basis rather than the (lost) original fills.

        Args:
            position: Position dataclass from the exchange client. Must
                have quantity > 0; otherwise a no-op.
        """
        if position.quantity <= 0:
            return
        if position.side == Side.SELL:
            # A SHORT credits cash on open, so its open_cost_basis is NEGATIVE. Adopting
            # one without the matching cash credit leaves the invariant off by -notional
            # — and the _check_balance auto-fix assumes excess-cash (long) direction, so
            # it would adjust the wrong way. Surface it instead of silently mis-fixing.
            logger.warning(
                "adopt_position: SHORT %s adopted without a cash credit — reconcile the "
                "short proceeds separately; the accounting invariant will read -notional",
                position.contract_id,
            )
        self._positions[position.contract_id] = _PositionState(
            side=position.side,
            quantity=position.quantity,
            fills_fifo=deque([(position.avg_entry_cents or 0, position.quantity)]),
        )

    def settle_contract(
        self,
        contract_id: str,
        market_outcome_yes: bool,
    ) -> int | None:
        """Settle an expired contract and realize P&L.

        Uses the FIFO position state to compute weighted-average entry cost,
        then delegates to record_settlement().  Automatically adjusts the
        outcome based on position side: a YES position wins when the market
        resolves YES, while a NO position wins when the market resolves NO.

        Args:
            contract_id: The contract to settle.
            market_outcome_yes: True if the market question resolved YES
                (e.g., BTC was above the strike at expiry).

        Returns:
            Realized P&L in cents for this settlement, or None if no open position.
        """
        pos = self._positions.get(contract_id)
        if pos is None or pos.quantity <= 0:
            return None

        # Compute weighted average entry from FIFO fills
        total_cost = sum(price * qty for price, qty in pos.fills_fifo)
        total_qty = sum(qty for _, qty in pos.fills_fifo)
        if total_qty <= 0:
            return None
        avg_entry = round(total_cost / total_qty)

        # Adjust for position side: YES holders win on YES outcome,
        # NO holders win on NO outcome.
        favorable = market_outcome_yes if pos.side == Side.YES else not market_outcome_yes

        realized_before = self._realized_pnl_cents
        # Pass the EXACT cost basis so realized is booked without the rounding
        # that avg_entry (a rounded per-unit price) would introduce on multi-lot
        # positions — see record_settlement / check_accounting_consistency.
        self.record_settlement(
            contract_id, favorable, total_qty, avg_entry, cost_basis_cents=total_cost
        )
        return self._realized_pnl_cents - realized_before

    def settle_contract_at(self, contract_id: str, yes_payout_cents: int) -> int | None:
        """Settle an expired binary contract at the venue's PRICE, not 100/0 (#2393).

        A "last fair price" settle pays a YES contract ``yes_payout_cents`` and a NO
        contract ``100 - yes_payout_cents``, per contract, in whole cents (KXHIGHMIA-26APR11
        paid 99 and 1). Realized = payout - the EXACT FIFO cost basis, as
        :meth:`settle_contract` books it. Returns the realized P&L, or ``None`` when there
        is no open YES/NO position; a directional (BUY/SELL) position is refused, as
        :meth:`record_settlement` refuses it. A payout that is not an int in [0, 100]
        raises: money here is never a float and never out of range.
        """
        if (
            isinstance(yes_payout_cents, bool)
            or not isinstance(yes_payout_cents, int)
            or not 0 <= yes_payout_cents <= 100
        ):
            raise ValueError(
                f"settle_contract_at: yes_payout_cents must be an int in [0, 100], "
                f"got {yes_payout_cents!r}"
            )
        pos = self._positions.get(contract_id)
        if pos is None or pos.quantity <= 0:
            return None
        if pos.side not in (Side.YES, Side.NO):
            logger.error(
                "settle_contract_at called on DIRECTIONAL position %s (side=%s) — only a "
                "YES/NO contract settles at a venue price",
                contract_id,
                pos.side.value,
            )
            return None
        total_cost = sum(price * qty for price, qty in pos.fills_fifo)
        total_qty = sum(qty for _, qty in pos.fills_fifo)
        if total_qty <= 0:
            return None
        per_contract = yes_payout_cents if pos.side == Side.YES else 100 - yes_payout_cents
        payout = per_contract * total_qty
        pnl = payout - total_cost
        self._realized_pnl_cents += pnl
        self._cash_cents += payout
        self._trade_count += 1
        if pnl > 0:
            self._winning_trades += 1
        del self._positions[contract_id]
        return pnl

    def preview_settlement(self, contract_id: str, market_outcome_yes: bool) -> int | None:
        """What :meth:`settle_contract` WOULD book for this outcome, changing nothing.

        The realized P&L of settling the open position now: ``100 × qty`` to the
        winning side minus the exact FIFO cost basis, ``0`` for a directional
        (BUY/SELL) position, which :meth:`record_settlement` refuses to book, and
        None when no position is open. Used to price a settle on the venue's
        verdict (``sibyl.learning.account_reconciliation``, #2358, R3).
        """
        pos = self._positions.get(contract_id)
        if pos is None or pos.quantity <= 0:
            return None
        total_cost = sum(price * qty for price, qty in pos.fills_fifo)
        total_qty = sum(qty for _, qty in pos.fills_fifo)
        if total_qty <= 0:
            return None
        if pos.side in (Side.BUY, Side.SELL):
            return 0
        favorable = market_outcome_yes if pos.side == Side.YES else not market_outcome_yes
        return (100 * total_qty if favorable else 0) - total_cost

    def preview_settlement_at(self, contract_id: str, yes_payout_cents: int) -> int | None:
        """What :meth:`settle_contract_at` WOULD book at this YES price, changing nothing:
        a "last fair price" settle priced for R3 (#2393). ``0`` for a directional position
        and ``None`` with none open, as :meth:`preview_settlement`."""
        pos = self._positions.get(contract_id)
        if pos is None or pos.quantity <= 0:
            return None
        total_cost = sum(price * qty for price, qty in pos.fills_fifo)
        total_qty = sum(qty for _, qty in pos.fills_fifo)
        if total_qty <= 0:
            return None
        if pos.side in (Side.BUY, Side.SELL):
            return 0
        per_contract = yes_payout_cents if pos.side == Side.YES else 100 - yes_payout_cents
        return per_contract * total_qty - total_cost

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def summary(self) -> dict:
        """Get P&L summary."""
        return {
            "total_equity_cents": self.total_equity_cents,
            "cash_cents": self._cash_cents,
            "realized_pnl_cents": self._realized_pnl_cents,
            "unrealized_pnl_cents": self._unrealized_pnl_cents,
            "daily_pnl_cents": self.daily_pnl_cents,
            "trade_count": self._trade_count,
            "winning_trades": self._winning_trades,
            "win_rate": round(self.win_rate, 4),
            "open_positions": sum(1 for p in self._positions.values() if p.quantity > 0),
        }

    # ------------------------------------------------------------------
    # Checkpointing
    # ------------------------------------------------------------------

    def save_checkpoint(
        self,
        path: str | Path,
        *,
        kill_switch_state: dict | None = None,
        drawdown_state: dict | None = None,
        tracked_orders: list[dict] | None = None,
        signal_settle_skips: dict[str, int] | None = None,
    ) -> None:
        """Serialize state to JSON for crash recovery.

        Writes atomically (write to temp then rename) to prevent
        corruption from partial writes during a crash.

        Optional ``kill_switch_state``, ``drawdown_state``, and
        ``tracked_orders`` are piggy-backed onto the same checkpoint
        file so all critical trading state survives restarts in a
        single atomic write. ``signal_settle_skips`` (per-reason
        signal-settlement sweep skip counters) rides along the same way —
        it is observability-only (read cross-process by the dashboard's
        measurement-health panel), never restored on load.
        """
        positions = {}
        for cid, pos in self._positions.items():
            if pos.quantity > 0:
                positions[cid] = {
                    "side": pos.side.value,
                    "quantity": pos.quantity,
                    "fills_fifo": list(pos.fills_fifo),
                    # Last mark-to-market price (per-unit cents), if priced this
                    # session. None when never marked → ledger leaves it unmarked.
                    "mark_cents": self._position_marks.get(cid),
                }

        # Append equity snapshot for Sharpe/Sortino calculation
        equity = self.total_equity_cents
        self._pnl_history.append(
            {
                "ts": datetime.now(UTC).isoformat(),
                "equity_cents": equity,
            }
        )
        # Keep last 10000 snapshots to bound checkpoint size
        if len(self._pnl_history) > 10000:
            self._pnl_history = self._pnl_history[-10000:]

        state: dict = {
            "initial_equity_cents": self._initial_equity_cents,
            "cash_cents": self._cash_cents,
            "realized_pnl_cents": self._realized_pnl_cents,
            "unrealized_pnl_cents": self._unrealized_pnl_cents,
            "day_start_equity_cents": self._day_start_equity_cents,
            "trade_count": self._trade_count,
            "winning_trades": self._winning_trades,
            "cumulative_fees_cents": self._cumulative_fees_cents,
            "positions": positions,
            "start_time": self._start_time,
            "pnl_history": self._pnl_history,
        }

        if kill_switch_state is not None:
            state["kill_switch"] = kill_switch_state
        if drawdown_state is not None:
            state["drawdown"] = drawdown_state
        if tracked_orders is not None:
            state["tracked_orders"] = tracked_orders
        if signal_settle_skips:
            state["signal_settle_skips"] = dict(signal_settle_skips)
        # Only when non-empty, so a book that never took a keyed adjustment writes
        # exactly the keys it always has.
        if self._applied_adjustment_keys:
            state["applied_adjustment_keys"] = sorted(self._applied_adjustment_keys)

        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.rename(p)

    @classmethod
    def from_checkpoint(cls, path: str | Path) -> PnLTracker:
        """Restore from a checkpoint file.

        Auxiliary state (kill_switch, drawdown) is available via
        :meth:`auxiliary_state` after loading — the factory reads it
        to seed KillSwitch and DrawdownMonitor.

        Raises:
            FileNotFoundError: If checkpoint file does not exist.
        """
        p = Path(path)
        try:
            state = json.loads(p.read_text())
        except json.JSONDecodeError as exc:
            logger.error("Checkpoint corrupt (invalid JSON): %s", p)
            raise ValueError(f"Checkpoint corrupt: {p}") from exc

        _required = {
            "initial_equity_cents",
            "cash_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "day_start_equity_cents",
            "trade_count",
            "winning_trades",
        }
        missing = _required - set(state.keys())
        if missing:
            raise ValueError(f"Checkpoint {p} missing keys: {missing}")

        tracker = cls(initial_equity_cents=state["initial_equity_cents"])
        tracker._cash_cents = state["cash_cents"]
        tracker._realized_pnl_cents = state["realized_pnl_cents"]
        tracker._unrealized_pnl_cents = state["unrealized_pnl_cents"]
        tracker._day_start_equity_cents = state["day_start_equity_cents"]
        tracker._trade_count = state["trade_count"]
        tracker._winning_trades = state["winning_trades"]
        # Optional — absent in checkpoints written before MEDIUM-4.
        tracker._cumulative_fees_cents = state.get("cumulative_fees_cents", 0)
        # Optional — absent unless a keyed adjustment was ever applied (#2358).
        tracker._applied_adjustment_keys = set(state.get("applied_adjustment_keys", []))

        for cid, pos_data in state.get("positions", {}).items():
            tracker._positions[cid] = _PositionState(
                side=Side(pos_data["side"]),
                quantity=pos_data["quantity"],
                fills_fifo=deque(tuple(fill) for fill in pos_data["fills_fifo"]),
            )

        # Restore PnL history and start time
        tracker._pnl_history = state.get("pnl_history", [])
        tracker._start_time = state.get(
            "start_time",
            datetime.now(UTC).isoformat(),
        )

        # Stash auxiliary state for factory to read via auxiliary_state()
        tracker._auxiliary = {
            "kill_switch": state.get("kill_switch"),
            "drawdown": state.get("drawdown"),
            "tracked_orders": state.get("tracked_orders"),
        }

        return tracker

    @property
    def auxiliary_state(self) -> dict:
        """Auxiliary component state from checkpoint.

        Returns a dict with ``"kill_switch"``, ``"drawdown"``, and
        ``"tracked_orders"`` keys.  Values are ``None`` if the
        checkpoint predates the extension or if the tracker was not
        loaded from a checkpoint.
        """
        return getattr(
            self,
            "_auxiliary",
            {
                "kill_switch": None,
                "drawdown": None,
                "tracked_orders": None,
            },
        )
