"""OTM put skew shift tracker for institutional hedging demand.

Tracks the spread between out-of-the-money put and call implied
volatilities as a proxy for institutional hedging demand.  When
institutions buy OTM puts for portfolio protection, the put-call
skew widens; monitoring this shift over time — and z-scoring it
against a historical lookback — yields a real-time hedging demand
signal useful for directional positioning.

The skew level is defined as mean(put_IV) - mean(call_IV) for a
given OTM strike band.  A positive skew indicates more expensive
puts (typical under normal conditions); a rapidly rising skew
suggests elevated hedging demand, while a falling skew suggests
complacency.

Reference: Bollen, N.P.B. & Whaley, R.E. (2004). "Does Net Buying
Pressure Affect the Shape of Implied Volatility Functions?"
Journal of Finance, 59(2), 711-753.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class SkewShiftConfig:
    """Configuration for the skew shift tracker.

    Attributes:
        lookback_periods: Number of past skew values for z-score
            computation.
        zscore_window: Maximum history length used for z-score
            rolling mean/std.
        otm_delta: Target delta for OTM puts (informational —
            caller selects the strikes).
        skew_ema_halflife: Halflife in periods for EMA smoothing
            of skew changes.
        hedging_threshold: Absolute z-score above which hedging
            demand is flagged as elevated.
    """

    lookback_periods: int = 20
    zscore_window: int = 60
    otm_delta: float = 0.25
    skew_ema_halflife: int = 5
    hedging_threshold: float = 1.5


@dataclass
class SkewShiftSignal:
    """Result of skew shift analysis.

    Attributes:
        skew_level: Current put-call skew (mean put IV - mean call IV).
        skew_change: Period-over-period skew change.
        skew_zscore: Z-score of current skew vs lookback.
        hedging_demand_proxy: Sigmoid-transformed z-score in [0, 1].
        is_elevated: True when |zscore| exceeds the configured threshold.
        direction: "hedging_up", "hedging_down", or "normal".
    """

    skew_level: float = 0.0
    skew_change: float = 0.0
    skew_zscore: float = 0.0
    hedging_demand_proxy: float = 0.5
    is_elevated: bool = False
    direction: str = "normal"


class SkewShiftTracker:
    """Track OTM put skew shifts as an institutional hedging demand proxy.

    Computes the put-call implied volatility skew (mean put IV minus
    mean call IV) and tracks its evolution over time.  A z-score against
    a historical lookback window flags periods of elevated or depressed
    hedging demand, which is transformed via a sigmoid into a continuous
    [0, 1] signal for downstream models.

    Usage::

        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38, 0.40])
        call_ivs = np.array([0.28, 0.27, 0.26])
        history = np.array([0.05, 0.06, 0.07, 0.08, 0.09])

        signal = tracker.compute(put_ivs, call_ivs, history)
        print(signal.direction)          # "hedging_up"
        print(signal.hedging_demand_proxy)  # 0.73

        features = tracker.extract_features(put_ivs, call_ivs, history)
        # {"skew_level": 0.107, "skew_change": 0.017, ...}

    Args:
        config: Optional configuration.  Defaults are calibrated for
            typical crypto options markets.
    """

    def __init__(self, config: SkewShiftConfig | None = None) -> None:
        self._config = config or SkewShiftConfig()
        logger.debug(
            "skew_shift_tracker_init",
            lookback=self._config.lookback_periods,
            hedging_threshold=self._config.hedging_threshold,
        )

    @property
    def config(self) -> SkewShiftConfig:
        """Return the tracker configuration."""
        return self._config

    def compute(
        self,
        put_ivs: np.ndarray,
        call_ivs: np.ndarray,
        history: np.ndarray | None = None,
    ) -> SkewShiftSignal:
        """Compute skew shift signal from current IVs and optional history.

        Args:
            put_ivs: Array of OTM put implied volatilities.
            call_ivs: Array of OTM call implied volatilities.
            history: Optional array of past skew values for z-score
                computation.  If *None* or empty, z-score defaults to 0.

        Returns:
            SkewShiftSignal with all computed fields.
        """
        put_ivs = np.asarray(put_ivs, dtype=np.float64)
        call_ivs = np.asarray(call_ivs, dtype=np.float64)

        if put_ivs.size == 0 or call_ivs.size == 0:
            logger.debug("skew_shift_empty_ivs")
            return SkewShiftSignal()

        skew = self._compute_skew(put_ivs, call_ivs)
        change = self._compute_change(skew, history)

        if history is not None:
            history = np.asarray(history, dtype=np.float64)

        if history is not None and history.size > 0:
            zscore = self._compute_zscore(skew, history)
        else:
            zscore = 0.0

        hedging = self._compute_hedging_demand(zscore)
        elevated = abs(zscore) > self._config.hedging_threshold

        if elevated and zscore > 0:
            direction = "hedging_up"
        elif elevated and zscore < 0:
            direction = "hedging_down"
        else:
            direction = "normal"

        signal = SkewShiftSignal(
            skew_level=skew,
            skew_change=change,
            skew_zscore=zscore,
            hedging_demand_proxy=hedging,
            is_elevated=elevated,
            direction=direction,
        )

        logger.debug(
            "skew_shift_computed",
            skew_level=round(skew, 6),
            skew_zscore=round(zscore, 4),
            direction=direction,
        )

        return signal

    def extract_features(
        self,
        put_ivs: np.ndarray,
        call_ivs: np.ndarray,
        history: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Extract a flat feature dictionary from skew shift analysis.

        Args:
            put_ivs: Array of OTM put implied volatilities.
            call_ivs: Array of OTM call implied volatilities.
            history: Optional past skew values for z-score.

        Returns:
            Dictionary of feature name to value.
        """
        signal = self.compute(put_ivs, call_ivs, history)
        return {
            "skew_level": signal.skew_level,
            "skew_change": signal.skew_change,
            "skew_zscore": signal.skew_zscore,
            "skew_hedging_demand": signal.hedging_demand_proxy,
            "skew_is_elevated": 1.0 if signal.is_elevated else 0.0,
            "skew_direction_up": 1.0 if signal.direction == "hedging_up" else 0.0,
            "skew_direction_down": 1.0 if signal.direction == "hedging_down" else 0.0,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _compute_skew(
        self, put_ivs: np.ndarray, call_ivs: np.ndarray
    ) -> float:
        """Compute the put-call skew as mean(put_IV) - mean(call_IV)."""
        return float(np.mean(put_ivs) - np.mean(call_ivs))

    def _compute_change(
        self, current_skew: float, history: np.ndarray | None
    ) -> float:
        """Compute period-over-period skew change.

        Returns the difference between the current skew and the last
        value in *history*.  Returns 0 if history is unavailable.
        """
        if history is None:
            return 0.0
        history = np.asarray(history, dtype=np.float64)
        if history.size == 0:
            return 0.0
        return current_skew - float(history[-1])

    def _compute_zscore(
        self, current_skew: float, history: np.ndarray
    ) -> float:
        """Compute the z-score of *current_skew* vs *history*.

        Uses at most ``zscore_window`` trailing values.  Returns 0
        when the standard deviation is zero (constant history).
        """
        history = np.asarray(history, dtype=np.float64)
        window = self._config.zscore_window
        h = history[-window:] if len(history) > window else history

        mean = float(np.mean(h))
        std = float(np.std(h))
        if std < 1e-12:
            return 0.0
        return (current_skew - mean) / std

    def _compute_hedging_demand(self, zscore: float) -> float:
        """Sigmoid transformation of z-score to [0, 1].

        Maps the z-score onto a logistic sigmoid so that large
        positive z-scores approach 1 (heavy hedging demand) and
        large negative z-scores approach 0 (complacency).  A z-score
        of 0 maps to 0.5 (neutral).
        """
        return 1.0 / (1.0 + np.exp(-zscore))
