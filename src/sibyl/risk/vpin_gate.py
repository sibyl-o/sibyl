"""VPIN (Volume-synchronized PIN) toxicity gate.

Estimates the probability of informed trading from trade flow imbalance
in volume-synchronized buckets (Easley, Lopez de Prado, O'Hara 2012).

High VPIN -> toxic order flow -> our limit orders get adversely selected.
Gate blocks or scales position sizes when toxicity exceeds threshold.

Usage::

    estimator = VPINEstimator(config)
    estimator.update(price_cents=50, volume=5, side="buy")
    result = estimator.check()
    if not result.approved:
        logger.warning("VPIN toxicity block: %.2f", estimator.vpin)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class VPINConfig:
    """Configuration for the VPIN toxicity estimator."""

    bucket_volume: int = 50       # Contracts per volume bucket
    n_buckets: int = 50           # Rolling window of buckets
    toxicity_threshold: float = 0.7   # Block above this VPIN
    scale_threshold: float = 0.5      # Scale between this and toxicity
    min_scale: float = 0.3            # Floor when scaling

    def __post_init__(self) -> None:
        if self.bucket_volume <= 0:
            raise ValueError(f"bucket_volume must be > 0, got {self.bucket_volume}")
        if self.n_buckets <= 0:
            raise ValueError(f"n_buckets must be > 0, got {self.n_buckets}")
        if not (0 < self.toxicity_threshold <= 1):
            raise ValueError(
                f"toxicity_threshold must be in (0, 1], got {self.toxicity_threshold}"
            )
        if not (0 <= self.scale_threshold < self.toxicity_threshold):
            raise ValueError(
                f"scale_threshold ({self.scale_threshold}) must be "
                f"< toxicity_threshold ({self.toxicity_threshold})"
            )


@dataclass
class VPINCheckResult:
    """Result from VPIN toxicity check."""

    approved: bool
    vpin: float = float("nan")
    reason: str = ""
    scaled: bool = False
    scale: float = 1.0


class VPINEstimator:
    """Volume-synchronized Probability of Informed Trading estimator.

    Aggregates trades into fixed-volume buckets.  In each bucket, the
    volume imbalance |V_buy - V_sell| / V_total estimates the fraction
    of informed trading.  VPIN is the rolling mean over n_buckets.
    """

    def __init__(self, config: VPINConfig | None = None) -> None:
        self._config = config or VPINConfig()
        self._buckets: deque[float] = deque(maxlen=self._config.n_buckets)
        self._buy_volume = 0
        self._sell_volume = 0

    @property
    def vpin(self) -> float:
        """Current VPIN estimate.  NaN if insufficient buckets."""
        if len(self._buckets) < self._config.n_buckets:
            return float("nan")
        return sum(self._buckets) / len(self._buckets)

    def update(self, price_cents: int, volume: int, side: str) -> None:
        """Process a trade tick.

        Args:
            price_cents: Trade price in cents.
            volume: Number of contracts traded.
            side: "buy" or "sell".
        """
        if side == "buy":
            self._buy_volume += volume
        else:
            self._sell_volume += volume

        total = self._buy_volume + self._sell_volume
        while total >= self._config.bucket_volume:
            bucket_total = self._config.bucket_volume
            frac = bucket_total / total
            buy_in_bucket = self._buy_volume * frac
            sell_in_bucket = self._sell_volume * frac

            imbalance = abs(buy_in_bucket - sell_in_bucket) / bucket_total
            self._buckets.append(imbalance)

            self._buy_volume -= round(buy_in_bucket)
            self._sell_volume -= round(sell_in_bucket)
            total = self._buy_volume + self._sell_volume

    def check(self) -> VPINCheckResult:
        """Check current VPIN against thresholds."""
        v = self.vpin
        cfg = self._config

        if math.isnan(v):
            return VPINCheckResult(
                approved=True, vpin=v, reason="insufficient_data",
            )

        if v >= cfg.toxicity_threshold:
            logger.info("VPIN toxicity block: %.3f >= %.3f", v, cfg.toxicity_threshold)
            return VPINCheckResult(
                approved=False, vpin=v,
                reason=f"vpin_toxic ({v:.3f} >= {cfg.toxicity_threshold})",
            )

        if v >= cfg.scale_threshold:
            spread = cfg.toxicity_threshold - cfg.scale_threshold
            t = (v - cfg.scale_threshold) / spread if spread > 0 else 1.0
            scale = 1.0 - t * (1.0 - cfg.min_scale)
            return VPINCheckResult(
                approved=True, vpin=v, scaled=True, scale=scale,
                reason=f"vpin_elevated ({v:.3f}, scale={scale:.2f})",
            )

        return VPINCheckResult(
            approved=True, vpin=v, reason="vpin_ok",
        )

    def reset(self) -> None:
        """Clear all accumulated state."""
        self._buckets.clear()
        self._buy_volume = 0
        self._sell_volume = 0
