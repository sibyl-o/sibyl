"""LOB replay engine for realistic fill simulation.

Walks through the order book to simulate fills with VWAP slippage,
partial fills, and participation rate limits.  Replaces the flat-cost
assumption in the backtester.

Reference: pmxt-polymarket-lob-data-backtest-replay [microstructure, P2].
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.markets.base import OrderBook

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LOBFillResult:
    """Result of simulating a fill against an order book snapshot."""

    filled: bool
    fill_price_cents: int  # VWAP fill price
    fill_quantity: int
    requested_quantity: int
    slippage_cents: float  # fill_price - mid_price
    levels_consumed: int
    remaining_quantity: int
    partial: bool


@dataclass
class LOBReplayConfig:
    """Configuration for LOB replay simulation."""

    max_participation_rate: float = 0.10  # max fraction of each level to take
    enable_partial_fills: bool = True
    impact_model: str = "linear"  # "linear" or "sqrt"

    def __post_init__(self) -> None:
        if not 0 < self.max_participation_rate <= 1.0:
            raise ValueError(
                f"max_participation_rate must be in (0, 1], got {self.max_participation_rate}"
            )


class LOBReplayEngine:
    """Simulate order fills by walking through the order book.

    For a BUY/YES order: consumes ask levels from lowest to highest.
    For a SELL/NO order: consumes bid levels from highest to lowest.

    Parameters
    ----------
    config : LOBReplayConfig | None
        Participation rate and fill settings.
    """

    def __init__(self, config: LOBReplayConfig | None = None) -> None:
        self._config = config or LOBReplayConfig()

    def simulate_fill(
        self,
        orderbook: OrderBook,
        side: str,
        quantity: int,
        limit_price_cents: int | None = None,
    ) -> LOBFillResult:
        """Simulate filling an order against the book.

        Parameters
        ----------
        orderbook : OrderBook
            Current order book snapshot.
        side : str
            ``"buy"`` / ``"yes"`` to consume asks, ``"sell"`` / ``"no"`` for bids.
        quantity : int
            Desired fill quantity (contracts).
        limit_price_cents : int | None
            Maximum price willing to pay (buy) or minimum (sell).
            ``None`` = market order (no limit).

        Returns
        -------
        LOBFillResult with VWAP price, slippage, etc.
        """
        is_buy = side.lower() in ("buy", "yes")

        if is_buy:
            levels = list(orderbook.yes_asks)  # ascending by price
        else:
            levels = list(orderbook.yes_bids)  # descending by price

        if not levels:
            return LOBFillResult(
                filled=False,
                fill_price_cents=0,
                fill_quantity=0,
                requested_quantity=quantity,
                slippage_cents=0.0,
                levels_consumed=0,
                remaining_quantity=quantity,
                partial=False,
            )

        mid = orderbook.mid_price_cents
        remaining = quantity
        total_cost = 0
        total_filled = 0
        levels_consumed = 0
        cfg = self._config

        for level in levels:
            if remaining <= 0:
                break

            # Limit price check
            if limit_price_cents is not None:
                if is_buy and level.price_cents > limit_price_cents:
                    break
                if not is_buy and level.price_cents < limit_price_cents:
                    break

            # Participation rate limit
            available = max(1, int(level.quantity * cfg.max_participation_rate))
            fill_qty = min(remaining, available)

            if fill_qty <= 0:
                continue

            total_cost += level.price_cents * fill_qty
            total_filled += fill_qty
            remaining -= fill_qty
            levels_consumed += 1

        if total_filled == 0:
            return LOBFillResult(
                filled=False,
                fill_price_cents=0,
                fill_quantity=0,
                requested_quantity=quantity,
                slippage_cents=0.0,
                levels_consumed=0,
                remaining_quantity=quantity,
                partial=False,
            )

        vwap = round(total_cost / total_filled)
        slippage = (vwap - mid) if mid is not None else 0.0
        if not is_buy:
            slippage = -slippage  # Selling: slippage is mid - fill_price

        filled = remaining == 0
        partial = not filled and total_filled > 0

        if not cfg.enable_partial_fills and partial:
            return LOBFillResult(
                filled=False,
                fill_price_cents=0,
                fill_quantity=0,
                requested_quantity=quantity,
                slippage_cents=0.0,
                levels_consumed=0,
                remaining_quantity=quantity,
                partial=False,
            )

        return LOBFillResult(
            filled=filled,
            fill_price_cents=vwap,
            fill_quantity=total_filled,
            requested_quantity=quantity,
            slippage_cents=slippage,
            levels_consumed=levels_consumed,
            remaining_quantity=remaining,
            partial=partial,
        )

    def simulate_trade_sequence(
        self,
        snapshots: list[OrderBook],
        trades: list[dict],
    ) -> list[LOBFillResult]:
        """Simulate a sequence of trades against successive snapshots.

        Parameters
        ----------
        snapshots : list[OrderBook]
            Order book at each timestep.
        trades : list[dict]
            Each dict has keys: side, quantity, limit_price_cents (optional).
        """
        results: list[LOBFillResult] = []
        for book, trade in zip(snapshots, trades):
            result = self.simulate_fill(
                book,
                side=trade["side"],
                quantity=trade["quantity"],
                limit_price_cents=trade.get("limit_price_cents"),
            )
            results.append(result)
        return results

    @staticmethod
    def compute_slippage_stats(results: list[LOBFillResult]) -> dict[str, float]:
        """Compute aggregate slippage statistics from fill results."""
        filled = [r for r in results if r.fill_quantity > 0]
        if not filled:
            return {
                "mean_slippage_cents": 0.0,
                "median_slippage_cents": 0.0,
                "max_slippage_cents": 0.0,
                "fill_rate": 0.0,
                "partial_rate": 0.0,
                "n_fills": 0,
            }

        slippages = [r.slippage_cents for r in filled]
        slippages_sorted = sorted(slippages)
        mid_idx = len(slippages_sorted) // 2

        n_partial = sum(1 for r in filled if r.partial)

        return {
            "mean_slippage_cents": sum(slippages) / len(slippages),
            "median_slippage_cents": slippages_sorted[mid_idx],
            "max_slippage_cents": max(slippages),
            "fill_rate": len(filled) / len(results) if results else 0.0,
            "partial_rate": n_partial / len(filled) if filled else 0.0,
            "n_fills": len(filled),
        }
