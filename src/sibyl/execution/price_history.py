"""Per-contract price history tracker with rolling statistics.

Extracts the ring-buffer + Z-score + velocity/acceleration logic from
MeanReversionStrategy into a shared service that any strategy or
monitoring component can consume.

Core stats computed from the buffer:
    - mean / population std dev
    - Z-score: (current - mean) / std  (None when std < 1e-9)
    - velocity: price[-1] - price[-1 - lookback]
    - acceleration: current_velocity - prev_velocity

All prices are in **cents** (1--99 for probability contracts).
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Data types
# ------------------------------------------------------------------


class PriceObservation(NamedTuple):
    """A single price tick recorded by the tracker."""

    timestamp: datetime
    price_cents: int
    volume: int


@dataclass(frozen=True, slots=True)
class PriceStats:
    """Rolling statistics for a single contract's price history."""

    mean: float
    std: float
    z_score: float | None
    velocity: float | None
    acceleration: float | None
    observation_count: int


# ------------------------------------------------------------------
# Tracker
# ------------------------------------------------------------------


class PriceHistoryTracker:
    """Per-contract ring buffer of price observations with rolling stats.

    Parameters
    ----------
    lookback_window : int
        Maximum observations kept per contract (deque maxlen).
    velocity_lookback : int
        Number of periods back for velocity/acceleration.
    min_observations : int
        Minimum observations required to compute stats (need >= 2 for std).
    """

    def __init__(
        self,
        lookback_window: int = 50,
        velocity_lookback: int = 5,
        min_observations: int = 2,
    ) -> None:
        if lookback_window < 1:
            raise ValueError("lookback_window must be >= 1")
        if velocity_lookback < 1:
            raise ValueError("velocity_lookback must be >= 1")
        if min_observations < 2:
            raise ValueError("min_observations must be >= 2")

        self._lookback_window = lookback_window
        self._velocity_lookback = velocity_lookback
        self._min_observations = min_observations
        self._buffers: dict[str, deque[PriceObservation]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record(
        self,
        contract_id: str,
        price_cents: int,
        volume: int = 0,
        timestamp: datetime | None = None,
    ) -> None:
        """Append a price observation to the contract's ring buffer.

        Auto-creates the buffer on first call for a given contract.
        """
        if contract_id not in self._buffers:
            self._buffers[contract_id] = deque(maxlen=self._lookback_window)

        obs = PriceObservation(
            timestamp=timestamp or datetime.now(UTC),
            price_cents=price_cents,
            volume=volume,
        )
        self._buffers[contract_id].append(obs)

    def get_stats(self, contract_id: str) -> PriceStats | None:
        """Compute rolling statistics from the buffer.

        Returns ``None`` if the contract has no data or fewer than
        *min_observations* recorded prices.
        """
        buf = self._buffers.get(contract_id)
        if buf is None or len(buf) < self._min_observations:
            return None

        prices = [obs.price_cents for obs in buf]
        n = len(prices)

        mean = sum(prices) / n
        std = self._population_std(prices, mean, n)

        z_score: float | None = None
        if std >= 1e-9:
            z_score = (prices[-1] - mean) / std

        velocity = self._compute_velocity(prices)
        acceleration = self._compute_acceleration(prices)

        return PriceStats(
            mean=mean,
            std=std,
            z_score=z_score,
            velocity=velocity,
            acceleration=acceleration,
            observation_count=n,
        )

    def get_history(self, contract_id: str) -> list[PriceObservation]:
        """Return a *copy* of the observation buffer as a plain list."""
        buf = self._buffers.get(contract_id)
        if buf is None:
            return []
        return list(buf)

    def last_price_change(self, contract_id: str) -> float:
        """Return price change between last two observations, or 0.0.

        Used by BVC-mode VPIN estimator to classify volume by price movement.
        """
        buf = self._buffers.get(contract_id)
        if buf is None or len(buf) < 2:
            return 0.0
        return float(buf[-1].price_cents - buf[-2].price_cents)

    @property
    def contract_ids(self) -> set[str]:
        """Set of all contract IDs currently tracked."""
        return set(self._buffers.keys())

    def clear(self, contract_id: str) -> None:
        """Remove all history for a contract."""
        self._buffers.pop(contract_id, None)

    # ------------------------------------------------------------------
    # Internal math (matches MeanReversionStrategy exactly)
    # ------------------------------------------------------------------

    @staticmethod
    def _population_std(prices: list[int], mean: float, n: int) -> float:
        """Population standard deviation (divide by *n*, not *n-1*)."""
        if n < 2:
            return 0.0
        variance = sum((x - mean) ** 2 for x in prices) / n
        return math.sqrt(variance)

    def _compute_velocity(self, prices: list[int]) -> float | None:
        """Rate of change over the velocity lookback window.

        Requires ``velocity_lookback + 1`` observations.
        """
        lb = self._velocity_lookback
        if len(prices) < lb + 1:
            return None
        return float(prices[-1] - prices[-1 - lb])

    def _compute_acceleration(self, prices: list[int]) -> float | None:
        """Change in velocity (second derivative).

        Requires ``velocity_lookback + 2`` observations so that two
        consecutive velocity readings are available.
        """
        lb = self._velocity_lookback
        if len(prices) < lb + 2:
            return None
        current_velocity = prices[-1] - prices[-1 - lb]
        prev_velocity = prices[-2] - prices[-2 - lb]
        return float(current_velocity - prev_velocity)
