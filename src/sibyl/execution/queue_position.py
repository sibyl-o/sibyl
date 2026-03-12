"""Queue position model for limit order placement.

Estimates how deep a resting limit order sits in the order book queue,
and whether it should be requoted for better fill probability. Tracks
historical fill times to compute empirical fill rates.

In prediction markets (Kalshi, Polymarket):
    - YES side bids rest on the yes_bids book (highest first)
    - YES side asks rest on the yes_asks book (lowest first)
    - Depth ahead = volume at the same or better price that arrived earlier
    - Since we cannot know exact queue position at the same price level,
      we estimate using total depth at prices strictly better than ours
      plus a fraction of depth at our price level.

Usage::

    from sibyl.execution.queue_position import (
        QueuePositionModel,
        QueuePositionConfig,
    )

    model = QueuePositionModel()
    pos = model.estimate(orderbook, our_price_cents=55, our_size=10,
                         our_side=Side.YES)
    if model.should_requote(pos):
        # cancel and resubmit at a more aggressive price
        ...
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

from sibyl.markets.base import OrderBook, Side

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class QueuePositionConfig:
    """Configuration for the queue position model.

    Attributes:
        max_wait_before_requote: Maximum estimated wait (seconds) before
            recommending a requote.
        min_depth_ratio_for_requote: Requote if depth_ahead exceeds this
            multiple of our order size.
        default_fill_rate: Assumed contracts per second when no history
            is available.
        same_price_fraction: Fraction of depth at our own price level
            assumed to be ahead of us (FIFO queue position estimate).
    """

    max_wait_before_requote: float = 120.0
    min_depth_ratio_for_requote: float = 5.0
    default_fill_rate: float = 1.0
    same_price_fraction: float = 0.5


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QueuePosition:
    """Estimated queue position for a resting limit order.

    Attributes:
        depth_ahead: Total contracts ahead of us in the queue.
        depth_ratio: ``depth_ahead / our_size`` -- how many times our
            order size is the depth in front.
        fill_probability: Estimated probability of fill from the
            :class:`FillProbabilityModel`, or ``NaN`` if unavailable.
        estimated_wait_seconds: ``depth_ahead / fill_rate`` -- expected
            time until our order reaches the front of the queue.
    """

    depth_ahead: int
    depth_ratio: float
    fill_probability: float
    estimated_wait_seconds: float


# ---------------------------------------------------------------------------
# QueuePositionModel
# ---------------------------------------------------------------------------


class QueuePositionModel:
    """Estimates order queue depth and recommends requotes.

    Maintains a rolling window of observed fill times to compute an
    empirical fill rate. When no history is available, falls back to
    :pyattr:`QueuePositionConfig.default_fill_rate`.
    """

    def __init__(
        self,
        config: QueuePositionConfig | None = None,
        fill_model: object | None = None,
    ) -> None:
        self._config = config or QueuePositionConfig()
        self._fill_model = fill_model  # FillProbabilityModel or None
        self._fill_times: deque[float] = deque(maxlen=100)
        self._no_fill_count: int = 0

    # ---- public API -------------------------------------------------------

    def estimate(
        self,
        order_book: OrderBook,
        our_price_cents: int,
        our_size: int,
        our_side: Side,
        submitted_at: float | None = None,
    ) -> QueuePosition:
        """Estimate our queue position in the order book.

        Args:
            order_book: Current order book snapshot.
            our_price_cents: Limit price of our resting order (cents).
            our_size: Size of our order (contracts).
            our_side: Which side we are resting on (YES or NO).
            submitted_at: Monotonic timestamp of order submission (used
                only for logging; not factored into the estimate).

        Returns:
            :class:`QueuePosition` with depth, ratio, fill probability,
            and estimated wait time.
        """
        if our_size <= 0:
            return QueuePosition(
                depth_ahead=0,
                depth_ratio=0.0,
                fill_probability=float("nan"),
                estimated_wait_seconds=0.0,
            )

        depth_ahead = self._compute_depth_ahead(
            order_book,
            our_price_cents,
            our_side,
        )
        depth_ratio = depth_ahead / our_size

        # Fill probability from FillProbabilityModel (if available)
        fill_prob = self._estimate_fill_probability(
            order_book,
            our_price_cents,
            our_size,
            our_side,
            depth_ratio,
        )

        # Estimated wait
        fill_rate = self.historical_fill_rate
        if fill_rate > 0:
            estimated_wait = depth_ahead / fill_rate
        else:
            estimated_wait = float("inf")

        return QueuePosition(
            depth_ahead=depth_ahead,
            depth_ratio=depth_ratio,
            fill_probability=fill_prob,
            estimated_wait_seconds=estimated_wait,
        )

    def should_requote(
        self,
        position: QueuePosition,
        tracked_order: object | None = None,
    ) -> bool:
        """Decide whether a resting order should be cancelled and requoted.

        Returns ``True`` when:
        1. ``depth_ratio`` exceeds the configured threshold, **and**
        2. ``estimated_wait_seconds`` exceeds the maximum wait.

        A ``tracked_order`` argument is accepted for future use (e.g.
        accounting for order age) but is currently ignored.
        """
        if position.depth_ratio < self._config.min_depth_ratio_for_requote:
            return False
        if position.estimated_wait_seconds < self._config.max_wait_before_requote:
            return False
        return True

    # ---- fill observation tracking ----------------------------------------

    def record_fill(self, order_id: str, wait_seconds: float) -> None:
        """Record a successful fill and its wait time.

        Args:
            order_id: The order that was filled (for logging).
            wait_seconds: Seconds between submission and fill.
        """
        if wait_seconds < 0:
            wait_seconds = 0.0
        self._fill_times.append(wait_seconds)
        logger.debug(
            "Recorded fill for %s: %.1fs wait",
            order_id[:8],
            wait_seconds,
        )

    def record_no_fill(self) -> None:
        """Record a failed fill (order cancelled or expired without filling)."""
        self._no_fill_count += 1

    # ---- properties -------------------------------------------------------

    @property
    def historical_fill_rate(self) -> float:
        """Empirical fill rate in contracts per second.

        Computed as ``1 / mean_wait_seconds`` from recent fills. Falls
        back to :pyattr:`QueuePositionConfig.default_fill_rate` when no
        history is available.
        """
        if not self._fill_times:
            return self._config.default_fill_rate

        mean_wait = sum(self._fill_times) / len(self._fill_times)
        if mean_wait <= 0:
            return self._config.default_fill_rate
        return 1.0 / mean_wait

    @property
    def fill_count(self) -> int:
        """Total fills recorded."""
        return len(self._fill_times)

    @property
    def no_fill_count(self) -> int:
        """Total no-fills recorded."""
        return self._no_fill_count

    # ---- internals --------------------------------------------------------

    def _compute_depth_ahead(
        self,
        order_book: OrderBook,
        our_price_cents: int,
        our_side: Side,
    ) -> int:
        """Compute total contracts ahead of us in the queue.

        For a **YES buy** (bid) at price P:
            - All bids at prices strictly > P are ahead (they are more
              aggressive and will fill first).
            - A fraction of bids at exactly P are ahead (FIFO within
              the same price level).

        For a **NO buy** (bid on the NO side):
            - Equivalent to a YES sell/ask. On Kalshi, a NO bid at
              price P means a YES ask at (100 - P).
            - All asks at prices strictly < (100 - P) are ahead.
            - A fraction of asks at exactly (100 - P) are ahead.
        """
        fraction = self._config.same_price_fraction

        if our_side == Side.YES:
            # We are a YES bid. Depth ahead comes from yes_bids at
            # strictly better prices, plus a fraction at our price.
            depth = 0
            for level in order_book.yes_bids:
                if level.price_cents > our_price_cents:
                    depth += level.quantity
                elif level.price_cents == our_price_cents:
                    depth += int(level.quantity * fraction)
            return depth
        else:
            # We are a NO bid. In Kalshi terms, a NO bid at P is a
            # YES ask at (100 - P). We look at yes_asks.
            equivalent_ask = 100 - our_price_cents
            depth = 0
            for level in order_book.yes_asks:
                if level.price_cents < equivalent_ask:
                    depth += level.quantity
                elif level.price_cents == equivalent_ask:
                    depth += int(level.quantity * fraction)
            return depth

    def _estimate_fill_probability(
        self,
        order_book: OrderBook,
        our_price_cents: int,
        our_size: int,
        our_side: Side,
        depth_ratio: float,
    ) -> float:
        """Estimate fill probability using the FillProbabilityModel.

        Returns ``NaN`` if no fill model is attached or not fitted.
        """
        if self._fill_model is None:
            return float("nan")

        # Lazy import to avoid circular dependency
        from sibyl.execution.fill_probability import FillProbabilityModel

        if not isinstance(self._fill_model, FillProbabilityModel):
            return float("nan")
        if not self._fill_model.is_fitted:
            return float("nan")

        # Compute features for the fill model
        spread = order_book.spread_cents
        spread_bps = float(spread) if spread is not None else 0.0

        # Depth ratio at best level
        if our_side == Side.YES:
            levels = order_book.yes_bids[:5]
        else:
            levels = order_book.yes_asks[:5]
        near_depth = sum(lvl.quantity for lvl in levels)
        book_depth_ratio = near_depth / our_size if our_size > 0 else 0.0

        try:
            prob = self._fill_model.predict(
                spread_bps=spread_bps,
                depth_ratio=book_depth_ratio,
                mid_vol=0.01,  # default; caller would need to supply
                size_pct=0.05,  # default; caller would need to supply
                horizon_s=120.0,  # default; caller would need to supply
                queue_depth_ratio=depth_ratio,
            )
            return prob
        except Exception:
            logger.debug("FillProbabilityModel.predict() failed", exc_info=True)
            return float("nan")
