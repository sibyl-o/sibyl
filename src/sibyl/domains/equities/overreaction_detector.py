"""Price-sentiment divergence detector for equity overreaction signals.

Detects mispricings where price moves and sentiment diverge, indicating
potential mean reversion opportunities.  Uses z-score analysis on rolling
windows of price changes and sentiment scores to flag statistically
significant divergences.

Academic basis:
    De Bondt & Thaler (1985) — Winner-loser effect: past losers outperform
    past winners over 3-5 year horizons, consistent with investor
    overreaction to salient news.

Usage::

    detector = OverreactionDetector()
    signal = detector.detect(price_changes, sentiment_scores)
    if signal.is_overreaction:
        print(f"{signal.direction}: divergence={signal.divergence_score:.2f}")

    features = detector.extract_features(price_changes, sentiment_scores)
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class OverreactionConfig:
    """Configuration for overreaction detection.

    Attributes:
        price_window: Days for the recent price-change slice used in the
            z-score numerator.
        sentiment_window: Days for the recent sentiment slice used in the
            z-score numerator.
        divergence_threshold: Absolute z-score divergence above which a
            signal is flagged as an overreaction.
        lookback_days: Rolling window length for z-score mean/std
            computation.
        decay_rate: Exponential decay factor for weighting recent
            observations when computing rolling statistics.
    """

    price_window: int = 5
    sentiment_window: int = 5
    divergence_threshold: float = 2.0
    lookback_days: int = 60
    decay_rate: float = 0.95


@dataclass
class OverreactionSignal:
    """Result of a single overreaction detection pass.

    Attributes:
        divergence_score: Signed divergence (price_z - sentiment_z).
            Positive means price rose relative to sentiment; negative
            means price fell relative to sentiment.
        price_z: Z-score of recent price changes.
        sentiment_z: Z-score of recent sentiment scores.
        is_overreaction: Whether ``|divergence_score|`` exceeds the
            configured threshold.
        direction: One of ``"bullish_overreaction"`` (price up, sentiment
            down — market may be ahead of fundamentals),
            ``"bearish_overreaction"`` (price down, sentiment up — market
            may be behind fundamentals), or ``"none"``.
        confidence: 0-1 sigmoid-scaled magnitude of the divergence.
    """

    divergence_score: float
    price_z: float
    sentiment_z: float
    is_overreaction: bool
    direction: str
    confidence: float


class OverreactionDetector:
    """Detect price-sentiment divergences via rolling z-score analysis.

    Compares z-scores of recent price changes against sentiment scores
    over a configurable lookback window.  Large divergences suggest the
    market has overreacted relative to underlying sentiment, creating
    potential mean-reversion entry points.

    Parameters:
        config: Optional :class:`OverreactionConfig`.  Uses defaults if
            *None*.
    """

    def __init__(self, config: OverreactionConfig | None = None) -> None:
        self.config = config or OverreactionConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def detect(
        self,
        price_changes: np.ndarray,
        sentiment_scores: np.ndarray,
    ) -> OverreactionSignal:
        """Compute an overreaction signal from price and sentiment arrays.

        Parameters:
            price_changes: Array of daily price changes (e.g. returns or
                absolute deltas).
            sentiment_scores: Array of daily sentiment scores aligned with
                the same dates as *price_changes*.

        Returns:
            An :class:`OverreactionSignal` summarising the divergence.
        """
        price_arr = np.asarray(price_changes, dtype=np.float64)
        sentiment_arr = np.asarray(sentiment_scores, dtype=np.float64)

        price_z = self._compute_zscore(price_arr, self.config.price_window)
        sentiment_z = self._compute_zscore(
            sentiment_arr,
            self.config.sentiment_window,
        )

        divergence = self._compute_divergence(price_z, sentiment_z)
        direction = self._classify_direction(divergence)
        confidence = self._compute_confidence(divergence)
        is_overreaction = abs(divergence) > self.config.divergence_threshold

        logger.debug(
            "overreaction_detect",
            price_z=round(price_z, 4),
            sentiment_z=round(sentiment_z, 4),
            divergence=round(divergence, 4),
            is_overreaction=is_overreaction,
        )

        return OverreactionSignal(
            divergence_score=divergence,
            price_z=price_z,
            sentiment_z=sentiment_z,
            is_overreaction=is_overreaction,
            direction=direction,
            confidence=confidence,
        )

    def extract_features(
        self,
        price_changes: np.ndarray,
        sentiment_scores: np.ndarray,
    ) -> dict[str, float]:
        """Return a flat feature dictionary suitable for model training.

        Keys:
            ``overreaction_divergence``, ``overreaction_price_z``,
            ``overreaction_sentiment_z``, ``overreaction_confidence``,
            ``overreaction_is_flag`` (1.0 or 0.0).

        Parameters:
            price_changes: Array of daily price changes.
            sentiment_scores: Array of daily sentiment scores.

        Returns:
            Dict of feature name to float value.
        """
        signal = self.detect(price_changes, sentiment_scores)
        return {
            "overreaction_divergence": signal.divergence_score,
            "overreaction_price_z": signal.price_z,
            "overreaction_sentiment_z": signal.sentiment_z,
            "overreaction_confidence": signal.confidence,
            "overreaction_is_flag": 1.0 if signal.is_overreaction else 0.0,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _compute_zscore(self, values: np.ndarray, window: int) -> float:
        """Compute the rolling z-score of the most recent *window* values.

        Uses exponential weighting (``config.decay_rate``) over the
        lookback period for mean and std, then scores the mean of the
        last *window* observations against that distribution.

        Returns 0.0 when the array is too short or standard deviation is
        zero (constant series).
        """
        lookback = self.config.lookback_days

        # Need at least window+1 observations for a meaningful z-score.
        if len(values) < window + 1:
            logger.debug(
                "zscore_short_array",
                length=len(values),
                required=window + 1,
            )
            return 0.0

        # Replace NaN with forward-fill to preserve temporal ordering,
        # then use non-NaN mask for the recent window only.
        clean = values.copy()
        # Forward-fill NaN: each NaN takes the previous value.
        for i in range(1, len(clean)):
            if np.isnan(clean[i]):
                clean[i] = clean[i - 1]
        # If leading values are still NaN (no prior value), drop them.
        first_valid = 0
        while first_valid < len(clean) and np.isnan(clean[first_valid]):
            first_valid += 1
        clean = clean[first_valid:]
        if len(clean) < window + 1:
            return 0.0

        # Use at most ``lookback`` observations ending just before the
        # recent window.
        if len(clean) > lookback + window:
            history = clean[-(lookback + window) : -window]
        else:
            history = clean[:-window]

        if len(history) == 0:
            return 0.0

        # Exponential weights for the history portion.
        n = len(history)
        weights = np.power(self.config.decay_rate, np.arange(n - 1, -1, -1))
        weights /= weights.sum()

        weighted_mean = float(np.dot(weights, history))
        weighted_var = float(np.dot(weights, (history - weighted_mean) ** 2))
        weighted_std = float(np.sqrt(weighted_var))

        if weighted_std < 1e-12:
            return 0.0

        recent_mean = float(np.mean(clean[-window:]))
        return (recent_mean - weighted_mean) / weighted_std

    def _compute_divergence(self, price_z: float, sentiment_z: float) -> float:
        """Signed divergence: price_z minus sentiment_z."""
        return price_z - sentiment_z

    def _classify_direction(self, divergence: float) -> str:
        """Map divergence to a human-readable direction label."""
        if abs(divergence) <= self.config.divergence_threshold:
            return "none"
        if divergence > 0:
            return "bullish_overreaction"
        return "bearish_overreaction"

    def _compute_confidence(self, divergence: float) -> float:
        """Sigmoid-scaled confidence in [0, 1].

        ``sigmoid(|divergence| - threshold)`` so that divergences near the
        threshold yield ~0.5 and extreme divergences approach 1.0.
        """
        x = abs(divergence) - self.config.divergence_threshold
        return float(1.0 / (1.0 + np.exp(-x)))
