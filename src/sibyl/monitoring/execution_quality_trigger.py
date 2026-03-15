"""Execution quality retrain trigger for closed-loop feedback.

Monitors edge capture rate (captured_edge / predicted_edge) over a rolling
window of trades. When the ratio degrades below a threshold for enough
trades, signals that the execution model should be retrained.

Closes the feedback loop: model -> execution -> monitor -> retrain.

Can be used standalone or as a SettlementBus subscriber.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class ExecutionQualityTrigger:
    """Monitors edge capture rate and triggers retrain on degradation.

    Args:
        min_trades: Minimum number of valid trades before triggering.
        edge_capture_threshold: Trigger when ratio falls below this.
            Default 0.3 means retrain if we capture less than 30% of
            predicted edge.
    """

    def __init__(
        self,
        min_trades: int = 50,
        edge_capture_threshold: float = 0.3,
    ) -> None:
        self._min_trades = min_trades
        self._threshold = edge_capture_threshold
        self._sum_predicted: float = 0.0
        self._sum_captured: float = 0.0
        self._n_trades: int = 0

    @property
    def n_trades(self) -> int:
        return self._n_trades

    @property
    def edge_capture_ratio(self) -> float:
        """Rolling sum(captured) / sum(predicted).

        Returns 1.0 if no trades have been recorded.  The ratio is signed:
        negative captured_edge values (adverse execution) produce a negative
        ratio, which correctly triggers retrain when below threshold.
        """
        if self._n_trades == 0 or self._sum_predicted == 0:
            return 1.0
        return self._sum_captured / self._sum_predicted

    def record_trade(
        self,
        predicted_edge: float,
        captured_edge: float,
    ) -> None:
        """Record a single trade's edge capture.

        Trades with zero or negative predicted edge are skipped (no
        meaningful edge capture ratio).

        Args:
            predicted_edge: Edge predicted by the model (cents).
            captured_edge: Edge actually captured after execution (cents).
        """
        if predicted_edge <= 0:
            return
        self._sum_predicted += predicted_edge
        self._sum_captured += captured_edge
        self._n_trades += 1

    def should_retrain(self) -> bool:
        """Check if edge capture has degraded enough to trigger retrain."""
        if self._n_trades < self._min_trades:
            return False
        return self.edge_capture_ratio < self._threshold

    def reset(self) -> None:
        """Clear accumulated stats after a retrain."""
        self._sum_predicted = 0.0
        self._sum_captured = 0.0
        self._n_trades = 0
