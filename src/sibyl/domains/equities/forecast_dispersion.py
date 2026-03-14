"""Analyst forecast dispersion as an uncertainty signal.

Extracts features from the cross-sectional dispersion of analyst EPS
estimates.  High dispersion indicates genuine uncertainty about a firm's
earnings trajectory and correlates with higher volatility, wider spreads,
and post-earnings drift magnitude.

Academic basis:
    Diether, Malloy & Scherbina (2002) — "Differences of Opinion and
    the Cross Section of Stock Returns."  Stocks with higher analyst
    forecast dispersion earn lower future returns on average (uncertainty
    penalty).

    Johnson (2004) — "Forecast Dispersion and the Cross Section of
    Expected Returns."  Reinterprets dispersion as a leverage-effect
    proxy when firms have risky debt.

    Barron, Kim, Lim & Stevens (1998) — "Using Analysts' Forecasts to
    Measure Properties of Analysts' Information Environment."  Decomposes
    dispersion into uncertainty and information asymmetry components.

Usage::

    extractor = ForecastDispersionExtractor()
    result = extractor.extract(
        estimates=np.array([2.10, 2.15, 1.95, 2.30, 2.05]),
        historical_dispersions=np.array([0.12, 0.15, 0.10, 0.18]),
    )
    print(f"CV={result.forecast_cv:.3f}, z={result.uncertainty_z:.2f}")

    features = extractor.extract_features(
        estimates=np.array([2.10, 2.15, 1.95, 2.30, 2.05]),
        prior_estimates=np.array([2.00, 2.10, 2.05, 2.20, 1.90]),
        historical_dispersions=np.array([0.12, 0.15, 0.10, 0.18]),
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ForecastDispersionConfig:
    """Configuration for forecast dispersion feature extraction.

    Attributes:
        lookback_quarters: Number of historical quarters for context.
        min_analysts: Minimum analyst count for reliable dispersion.
        cv_threshold: Coefficient-of-variation threshold for high-dispersion flag.
        zscore_lookback: Number of quarters of historical dispersion for z-scoring.
    """

    lookback_quarters: int = 4
    min_analysts: int = 3
    cv_threshold: float = 0.5
    zscore_lookback: int = 8


@dataclass
class ForecastDispersionResult:
    """Output of forecast dispersion extraction.

    Attributes:
        forecast_dispersion: Standard deviation of analyst EPS estimates.
        forecast_cv: Coefficient of variation (std / |mean|).
        n_analysts: Number of analyst estimates used.
        revision_momentum: Trailing revision direction in [-1, 1].
        uncertainty_z: Z-score of current dispersion vs historical.
    """

    forecast_dispersion: float
    forecast_cv: float
    n_analysts: int
    revision_momentum: float
    uncertainty_z: float


class ForecastDispersionExtractor:
    """Extract uncertainty features from analyst forecast dispersion.

    Analyst estimate dispersion captures genuine disagreement about a
    firm's earnings trajectory.  The extractor computes raw dispersion,
    coefficient of variation, revision momentum (direction of recent
    estimate changes), and a z-score of current dispersion relative to
    historical levels.

    Parameters:
        config: Optional :class:`ForecastDispersionConfig`.
            Uses defaults if *None*.
    """

    def __init__(self, config: ForecastDispersionConfig | None = None) -> None:
        self.config = config or ForecastDispersionConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def extract(
        self,
        estimates: np.ndarray,
        historical_dispersions: np.ndarray | None = None,
    ) -> ForecastDispersionResult:
        """Compute dispersion features from analyst estimates.

        Args:
            estimates: 1-D array of analyst EPS estimates for the
                current quarter.
            historical_dispersions: Optional 1-D array of past dispersion
                values (std of estimates) for z-scoring.

        Returns:
            :class:`ForecastDispersionResult` with all computed features.
            Fields are ``NaN`` when there are fewer than
            ``config.min_analysts`` estimates.
        """
        arr = np.asarray(estimates, dtype=np.float64).ravel()
        n = int(len(arr))

        if n < self.config.min_analysts:
            logger.debug(
                "Too few analysts (%d < %d) — returning NaN result",
                n,
                self.config.min_analysts,
            )
            return ForecastDispersionResult(
                forecast_dispersion=float("nan"),
                forecast_cv=float("nan"),
                n_analysts=n,
                revision_momentum=float("nan"),
                uncertainty_z=float("nan"),
            )

        dispersion = self._compute_dispersion(arr)
        cv = self._compute_cv(arr)
        uncertainty_z = self._compute_uncertainty_z(dispersion, historical_dispersions)

        return ForecastDispersionResult(
            forecast_dispersion=dispersion,
            forecast_cv=cv,
            n_analysts=n,
            revision_momentum=float("nan"),  # no prior estimates in this method
            uncertainty_z=uncertainty_z,
        )

    def extract_features(
        self,
        estimates: np.ndarray,
        prior_estimates: np.ndarray | None = None,
        historical_dispersions: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Return a flat dict of named features for integration.

        Args:
            estimates: 1-D array of current analyst EPS estimates.
            prior_estimates: Optional 1-D array of previous-period
                estimates (same analysts, prior quarter) for computing
                revision momentum.
            historical_dispersions: Optional 1-D array of past
                dispersion values for z-scoring.

        Returns:
            Dict mapping feature names to float values.
        """
        arr = np.asarray(estimates, dtype=np.float64).ravel()
        n = int(len(arr))

        if n < self.config.min_analysts:
            logger.debug(
                "Too few analysts (%d < %d) — returning NaN features",
                n,
                self.config.min_analysts,
            )
            return {
                "forecast_dispersion": float("nan"),
                "forecast_cv": float("nan"),
                "n_analysts": float(n),
                "revision_momentum": float("nan"),
                "uncertainty_z": float("nan"),
            }

        dispersion = self._compute_dispersion(arr)
        cv = self._compute_cv(arr)
        revision = self._compute_revision_momentum(arr, prior_estimates)
        uncertainty_z = self._compute_uncertainty_z(dispersion, historical_dispersions)

        return {
            "forecast_dispersion": dispersion,
            "forecast_cv": cv,
            "n_analysts": float(n),
            "revision_momentum": revision,
            "uncertainty_z": uncertainty_z,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_dispersion(estimates: np.ndarray) -> float:
        """Standard deviation of analyst estimates (ddof=1).

        Returns 0.0 for single-element arrays (no variation).
        """
        if len(estimates) < 2:
            return 0.0
        return float(np.std(estimates, ddof=1))

    @staticmethod
    def _compute_cv(estimates: np.ndarray) -> float:
        """Coefficient of variation = std / |mean|.

        Returns ``NaN`` when mean is zero (undefined CV).
        """
        if len(estimates) < 2:
            return float("nan")
        mean = float(np.mean(estimates))
        if mean == 0.0:
            return float("nan")
        std = float(np.std(estimates, ddof=1))
        return float(std / abs(mean))

    @staticmethod
    def _compute_revision_momentum(
        current: np.ndarray,
        prior: np.ndarray | None,
    ) -> float:
        """Fraction of analysts that revised upward minus downward.

        Returns a value in [-1, 1]:
        - +1 means all analysts revised upward.
        - -1 means all analysts revised downward.
        - 0 means balanced or no change.

        If *prior* is ``None`` or lengths differ, returns ``NaN``.
        """
        if prior is None:
            return float("nan")

        prior_arr = np.asarray(prior, dtype=np.float64).ravel()
        if len(prior_arr) != len(current):
            logger.debug(
                "Estimate count mismatch (current=%d, prior=%d) — cannot compute momentum",
                len(current),
                len(prior_arr),
            )
            return float("nan")

        if len(current) == 0:
            return float("nan")

        diffs = current - prior_arr
        up = int(np.sum(diffs > 0))
        down = int(np.sum(diffs < 0))
        total = up + down
        if total == 0:
            return 0.0
        return float((up - down) / len(current))

    @staticmethod
    def _compute_uncertainty_z(
        current_dispersion: float,
        historical: np.ndarray | None,
    ) -> float:
        """Z-score of current dispersion relative to historical values.

        z = (current - mean(historical)) / std(historical)

        Returns ``NaN`` if historical data is insufficient (< 2 values)
        or has zero standard deviation.
        """
        if historical is None:
            return float("nan")

        hist = np.asarray(historical, dtype=np.float64).ravel()
        if len(hist) < 2:
            return float("nan")

        mean = float(np.mean(hist))
        std = float(np.std(hist, ddof=1))
        if std == 0.0:
            return float("nan")

        return float((current_dispersion - mean) / std)
