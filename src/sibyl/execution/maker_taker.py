"""Maker/taker optimizer for order type selection.

Decides whether to post a limit order (maker) or cross the spread (taker)
based on edge magnitude, fill probability, edge decay rate, and spread cost.

Kalshi fees are flat 1 cent/side (no maker/taker differential), so the
optimization is about spread crossing cost vs fill risk vs edge decay.

Expected P&L comparison:
    E[taker] = edge - spread/2 - fee          (certain fill, immediate)
    E[maker] = fill_prob * edge * decay - fee  (uncertain fill, delayed)

where decay = exp(-ln(2) * queue_time / half_life) captures edge decay
while waiting in the queue.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class MakerTakerDecision:
    """Result of maker/taker optimization."""

    style: str  # "maker" or "taker"
    taker_ev: float  # expected value of taking
    maker_ev: float  # expected value of making
    expected_improvement_cents: float  # EV gain vs the worse option

    @property
    def reason(self) -> str:
        if self.style == "taker":
            return "crossing spread (immediate fill, edge decays fast or fill prob low)"
        return "posting limit (saving spread, edge stable, fill prob adequate)"


class MakerTakerOptimizer:
    """Recommends maker vs taker based on expected P&L comparison.

    Args:
        fee_cents: Per-side fee in cents. Kalshi = 1 cent.
        expected_queue_hours: Average time to fill a limit order.
    """

    def __init__(
        self,
        fee_cents: float = 1.0,
        expected_queue_hours: float = 0.5,
    ) -> None:
        self._fee = fee_cents
        self._queue_hours = expected_queue_hours

    def recommend(
        self,
        edge_cents: float,
        fill_prob: float,
        spread_cents: float,
        edge_half_life_hours: float,
    ) -> MakerTakerDecision:
        """Decide maker vs taker for an order.

        Args:
            edge_cents: Predicted edge in cents (model_prob - market_prob)*100.
            fill_prob: Estimated probability a limit order fills (0-1).
            spread_cents: Current bid-ask spread in cents.
            edge_half_life_hours: Time for edge to decay to half. Longer =
                more stable edge = more tolerance for waiting.

        Returns:
            MakerTakerDecision with recommended style and EV breakdown.
        """
        # Taker: certain fill, pay half-spread + fee
        taker_ev = edge_cents - spread_cents / 2.0 - self._fee

        # Maker: save spread but uncertain fill and edge decays
        half_life = max(edge_half_life_hours, 0.01)
        decay = math.exp(-math.log(2) * self._queue_hours / half_life)
        maker_ev = fill_prob * edge_cents * decay - self._fee

        if taker_ev >= maker_ev:
            style = "taker"
        else:
            style = "maker"

        improvement = abs(taker_ev - maker_ev)

        return MakerTakerDecision(
            style=style,
            taker_ev=taker_ev,
            maker_ev=maker_ev,
            expected_improvement_cents=improvement,
        )
