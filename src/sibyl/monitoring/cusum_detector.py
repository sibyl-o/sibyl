"""CUSUM (Cumulative Sum) structural break detector.

Implements Page's two-sided CUSUM algorithm with Welford online mean
estimation for sequential change-point detection in contract price series.

When a structural break is detected, the detector enters a configurable
cooldown period during which new entry signals should be suppressed.
The idea: a sudden price jump indicates the market has new information
that our model hasn't incorporated yet -- pause entries until the new
regime stabilises.

Reference:
    Page, E.S. (1954). "Continuous Inspection Schemes."
    Biometrika, 41(1/2), pp. 100-115.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class CUSUMConfig:
    """Configuration for the CUSUM detector.

    Attributes:
        threshold: Detection threshold *h* for the CUSUM statistic.
            Larger values require a more pronounced shift to trigger.
        drift: Expected mean shift magnitude *v* (allowance / slack).
            Values below this are absorbed without accumulating.
        cooldown_seconds: Seconds to suppress new entries after a break.
        use_logit: When True, transform prices via logit before accumulating.
            This is the correct approach for prediction market prices (1-99¢)
            which converge to 0/1 at settlement, breaking raw-price
            stationarity.  Log-odds increments are the prediction market
            analogue of log returns for equities (Quant SE #1, Item 6.5).
        adaptive_threshold: When True, threshold is computed as
            ``adaptive_multiplier * observed_std`` after a warmup period.
            Falls back to the fixed ``threshold`` until warmup completes.
        adaptive_multiplier: Multiplier *k* for adaptive threshold
            (threshold = k * std).  Only used when ``adaptive_threshold``
            is True.
        adaptive_warmup: Minimum observations before adaptive threshold
            takes effect.
    """

    threshold: float = 5.0
    drift: float = 0.5
    cooldown_seconds: int = 300  # 5 minutes
    use_logit: bool = False
    adaptive_threshold: bool = False
    adaptive_multiplier: float = 5.0
    adaptive_warmup: int = 20


class CUSUMDetector:
    """Two-sided CUSUM detector for structural breaks in price series.

    Uses Page's CUSUM algorithm with Welford online mean estimation.
    Detects both upward and downward mean shifts.

    Usage::

        detector = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        for price in price_stream:
            if detector.update(price):
                print("Break detected!")
            if detector.in_cooldown():
                # suppress new entry signals
                pass
    """

    def __init__(self, config: CUSUMConfig | None = None) -> None:
        self._config = config or CUSUMConfig()
        self._pos: float = 0.0  # Positive CUSUM statistic (upward shift)
        self._neg: float = 0.0  # Negative CUSUM statistic (downward shift)
        self._mean: float | None = None  # Running mean (Welford)
        self._m2: float = 0.0  # Welford M2 for online variance
        self._n: int = 0
        self._last_break_time: float | None = None  # monotonic time of last break

    # -- Public API ----------------------------------------------------------

    @staticmethod
    def _logit(value: float) -> float:
        """Transform price in cents (1-99) to log-odds space."""
        import math

        p = max(0.01, min(0.99, value / 100.0))
        return math.log(p / (1.0 - p))

    def update(self, value: float) -> bool:
        """Update with a new price observation.

        Returns ``True`` if a structural break was detected on this update.
        The CUSUM statistics are reset after detection so the detector
        immediately begins monitoring for the next change point.

        When ``use_logit`` is enabled, the value is first transformed to
        log-odds space before accumulation.
        """
        if self._config.use_logit:
            value = self._logit(value)

        self._n += 1

        # First observation: initialise running mean, no detection possible.
        if self._mean is None:
            self._mean = value
            return False

        # Deviation from running mean
        delta = value - self._mean

        # Update Welford running mean and variance
        self._mean += delta / self._n
        delta2 = value - self._mean
        self._m2 += delta * delta2

        # Two-sided CUSUM accumulation
        self._pos = max(0.0, self._pos + delta - self._config.drift)
        self._neg = max(0.0, self._neg - delta - self._config.drift)

        # Determine effective threshold (adaptive or fixed)
        effective_threshold = self._effective_threshold

        # Check threshold
        if self._pos > effective_threshold or self._neg > effective_threshold:
            direction = "up" if self._pos > self._neg else "down"
            statistic = max(self._pos, self._neg)
            logger.warning(
                "cusum_break detected: direction=%s statistic=%.2f threshold=%.2f n=%d",
                direction,
                statistic,
                effective_threshold,
                self._n,
            )
            # Reset accumulators so detection starts fresh
            self._pos = 0.0
            self._neg = 0.0
            self._last_break_time = time.monotonic()
            return True

        return False

    def in_cooldown(self) -> bool:
        """Check if currently in post-break cooldown.

        Returns ``True`` if a break was detected within the last
        ``cooldown_seconds``.
        """
        if self._last_break_time is None:
            return False
        elapsed = time.monotonic() - self._last_break_time
        still_in = elapsed < self._config.cooldown_seconds
        if not still_in:
            logger.info(
                "cusum_cooldown_expired after %.1fs (threshold=%ds)",
                elapsed,
                self._config.cooldown_seconds,
            )
            # Clear so we only log once per cooldown cycle
            self._last_break_time = None
        return still_in

    def reset(self) -> None:
        """Clear all accumulated state (statistics, mean, cooldown)."""
        self._pos = 0.0
        self._neg = 0.0
        self._mean = None
        self._m2 = 0.0
        self._n = 0
        self._last_break_time = None

    # -- Introspection -------------------------------------------------------

    @property
    def pos_statistic(self) -> float:
        """Current positive CUSUM statistic."""
        return self._pos

    @property
    def neg_statistic(self) -> float:
        """Current negative CUSUM statistic."""
        return self._neg

    @property
    def observation_count(self) -> int:
        """Total observations processed."""
        return self._n

    @property
    def running_mean(self) -> float | None:
        """Current Welford running mean (None if no observations)."""
        return self._mean

    @property
    def observed_std(self) -> float | None:
        """Current observed standard deviation (None if < 2 observations)."""
        if self._n < 2:
            return None
        import math

        return math.sqrt(self._m2 / (self._n - 1))

    @property
    def _effective_threshold(self) -> float:
        """Return the active threshold, adaptive or fixed."""
        if (
            self._config.adaptive_threshold
            and self._n >= self._config.adaptive_warmup
        ):
            std = self.observed_std
            if std is not None and std > 0:
                return self._config.adaptive_multiplier * std
        return self._config.threshold
