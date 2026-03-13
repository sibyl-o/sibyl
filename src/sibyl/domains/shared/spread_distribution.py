"""Elo/Glicko-2 extended point spread distribution model.

Predicts spread distributions from Glicko-2 rating differentials using
skew-normal fitting on historical margin-vs-rating-diff data.

The core idea: Elo difference maps linearly to expected margin
(~25 Elo points per 1 point of spread), and residuals are approximately
Gaussian. Fitting on historical data recovers the true conversion factor,
residual standard deviation, and any skewness in the margin distribution.

No scipy dependency — uses math.erfc for normal CDF (codebase convention).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np

from sibyl.domains.shared.glicko2 import Glicko2Rating

logger = logging.getLogger(__name__)

# Known z-scores for percentile computation (no inverse-CDF needed)
_Z_SCORES: dict[int, float] = {
    10: -1.2816,
    25: -0.6745,
    50: 0.0,
    75: 0.6745,
    90: 1.2816,
}


def _normal_cdf(x: float) -> float:
    """Normal CDF using math.erfc (codebase convention -- no scipy)."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _normal_pdf(x: float) -> float:
    """Standard normal PDF."""
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


@dataclass(frozen=True)
class SpreadDistConfig:
    """Configuration for spread distribution model.

    Attributes:
        base_std: NFL-calibrated standard deviation of game margins.
        elo_to_spread_factor: Conversion from Elo difference to expected margin.
            Every 25 Elo points ~ 1 point of spread (factor ~ 0.04).
        skewness: Default skewness (0.0 = symmetric normal).
        min_games_for_fit: Minimum observations required for fit_from_history.
    """

    base_std: float = 13.5
    elo_to_spread_factor: float = 0.04
    skewness: float = 0.0
    min_games_for_fit: int = 100


@dataclass
class SpreadDistribution:
    """Result of a spread distribution prediction.

    Attributes:
        expected_margin: Expected point margin (positive = home favored).
        std: Standard deviation of the margin distribution.
        skewness: Sample skewness of the fitted residuals (informational).
        cover_prob: P(margin > spread_line).
        over_prob: P(total > total_line).
        percentiles: Margin distribution percentiles {10, 25, 50, 75, 90}.
    """

    expected_margin: float
    std: float
    skewness: float
    cover_prob: float
    over_prob: float
    percentiles: dict[int, float] = field(default_factory=dict)


class SpreadDistributionModel:
    """Predicts point spread distributions from Glicko-2 ratings.

    Can operate with config defaults or be fitted on historical data
    via ``fit_from_history`` for sport-specific calibration.
    """

    def __init__(self, config: SpreadDistConfig | None = None) -> None:
        self._config = config or SpreadDistConfig()
        self._fitted_std: float | None = None
        self._fitted_skew: float | None = None
        self._fitted_factor: float | None = None

    # -- Public API ----------------------------------------------------------

    def predict(
        self,
        home_rating: Glicko2Rating,
        away_rating: Glicko2Rating,
        *,
        spread_line: float = 0.0,
        total_line: float = 0.0,
    ) -> SpreadDistribution:
        """Predict spread distribution from Glicko-2 ratings.

        Args:
            home_rating: Home team Glicko-2 rating.
            away_rating: Away team Glicko-2 rating.
            spread_line: Spread line to compute cover probability against.
            total_line: Total line to compute over probability against.

        Returns:
            SpreadDistribution with expected margin, probabilities,
            and percentiles.
        """
        factor = self._fitted_factor or self._config.elo_to_spread_factor
        std = self._fitted_std or self._config.base_std
        skew = self._fitted_skew or self._config.skewness

        elo_diff = home_rating.elo - away_rating.elo
        expected_margin = elo_diff * factor

        cover = self.cover_probability(expected_margin, std, spread_line)
        over = self.total_probability(expected_margin, std, total_line)
        pcts = self.margin_percentiles(expected_margin, std)

        return SpreadDistribution(
            expected_margin=expected_margin,
            std=std,
            skewness=skew,
            cover_prob=cover,
            over_prob=over,
            percentiles=pcts,
        )

    def fit_from_history(
        self,
        margins: np.ndarray,
        rating_diffs: np.ndarray,
    ) -> None:
        """Fit model parameters from historical margin-vs-rating-diff data.

        Performs OLS regression of margins on rating_diffs to recover the
        conversion factor. Computes residual std and sample skewness.

        Args:
            margins: Observed game margins (home - away), shape (N,).
            rating_diffs: Elo differences (home_elo - away_elo), shape (N,).

        Raises:
            ValueError: If fewer than ``min_games_for_fit`` observations.
        """
        n = len(margins)
        if n < self._config.min_games_for_fit:
            msg = (
                f"Need >= {self._config.min_games_for_fit} games for fit, "
                f"got {n}"
            )
            raise ValueError(msg)

        margins = np.asarray(margins, dtype=np.float64)
        rating_diffs = np.asarray(rating_diffs, dtype=np.float64)

        # OLS: margin = factor * rating_diff + intercept
        # Solve via normal equations: [X'X]^{-1} X'y
        x_mat = np.column_stack([rating_diffs, np.ones(n)])
        coeffs = np.linalg.lstsq(x_mat, margins, rcond=None)[0]
        self._fitted_factor = float(coeffs[0])

        # Residuals
        predicted = rating_diffs * self._fitted_factor + coeffs[1]
        residuals = margins - predicted
        self._fitted_std = float(np.std(residuals, ddof=1))

        # Sample skewness: E[(x-mu)^3] / sigma^3
        if self._fitted_std > 0:
            centered = residuals - np.mean(residuals)
            m3 = float(np.mean(centered**3))
            self._fitted_skew = m3 / (self._fitted_std**3)
        else:
            self._fitted_skew = 0.0

        logger.info(
            "Fitted spread model: factor=%.4f, std=%.2f, skew=%.3f (n=%d)",
            self._fitted_factor,
            self._fitted_std,
            self._fitted_skew,
            n,
        )

    def cover_probability(
        self,
        expected_margin: float,
        std: float,
        spread_line: float,
    ) -> float:
        """P(margin > spread_line).

        Args:
            expected_margin: Expected point margin.
            std: Standard deviation of the margin distribution.
            spread_line: The spread line to cover.

        Returns:
            Probability that the actual margin exceeds the spread line.
        """
        if std <= 0:
            return 1.0 if expected_margin > spread_line else 0.0
        z = (spread_line - expected_margin) / std
        return 1.0 - _normal_cdf(z)

    def total_probability(
        self,
        expected_total: float,
        std: float,
        total_line: float,
    ) -> float:
        """P(total > total_line).

        Args:
            expected_total: Expected combined score.
            std: Standard deviation of the total distribution.
            total_line: The over/under line.

        Returns:
            Probability that the actual total exceeds the total line.
        """
        if std <= 0:
            return 1.0 if expected_total > total_line else 0.0
        z = (total_line - expected_total) / std
        return 1.0 - _normal_cdf(z)

    def margin_percentiles(
        self,
        expected_margin: float,
        std: float,
    ) -> dict[int, float]:
        """Compute percentiles of the margin distribution.

        Uses known z-scores for {10, 25, 50, 75, 90} percentiles.

        Args:
            expected_margin: Expected point margin.
            std: Standard deviation of the margin distribution.

        Returns:
            Dict mapping percentile -> margin value.
        """
        return {
            pct: expected_margin + z * std for pct, z in _Z_SCORES.items()
        }
