"""Savitzky-Golay feature denoising for crypto training data.

Applies S-G polynomial smoothing to noisy time-series features
(momentum, volatility, volume) during training. This preserves
trend structure while reducing sample-to-sample noise.

Reference: Arxiv 2506.05764 — S-G smoothing "always improved
accuracy" across all models tested.

NOTE: Applied at training time only (on sorted temporal samples).
At inference time, features are computed from a rolling window
that already provides some smoothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)

# Feature groups that benefit from S-G smoothing.
# These are noisy time-series derivatives where sample-to-sample
# variation is mostly noise, not signal.
DEFAULT_DENOISE_FEATURES: list[str] = [
    # Momentum (log returns at various lookbacks)
    "ret_1h",
    "ret_4h",
    "ret_1d",
    "ret_3d",
    "ret_7d",
    "ret_14d",
    "ret_30d",
    "ret_90d",
    # Volatility (rolling std estimates)
    "vol_1d",
    "vol_7d",
    "vol_30d",
    "vol_90d",
    "vol_of_vol",
    "parkinson_vol",
    # Volume ratios
    "vol_ratio_7d",
    "vol_ratio_30d",
    "obv_slope_7d",
    "vol_zscore",
    # Microstructure
    "ibs",
    "return_skewness",
    "sma_cross",
    # VRP features
    "vrp_momentum",
    "vrp_zscore",
]


@dataclass
class DenoiseConfig:
    """Configuration for Savitzky-Golay denoising."""

    window_length: int = 7  # Must be odd; higher = more smoothing
    polyorder: int = 2  # Polynomial order; 2 = quadratic (preserves curvature)
    features: list[str] = field(
        default_factory=lambda: list(DEFAULT_DENOISE_FEATURES)
    )
    min_samples: int = 15  # Need at least this many samples to apply S-G

    def __post_init__(self) -> None:
        if self.window_length % 2 == 0:
            self.window_length += 1  # Ensure odd
        if self.polyorder >= self.window_length:
            self.polyorder = self.window_length - 1


class SavitzkyGolayDenoiser:
    """Apply Savitzky-Golay smoothing to noisy feature columns.

    S-G filter fits a polynomial of degree ``polyorder`` to each window
    of ``window_length`` consecutive samples, then evaluates the polynomial
    at the center point. This preserves peaks and trends better than
    moving averages while reducing high-frequency noise.

    Usage::

        denoiser = SavitzkyGolayDenoiser()
        X_smooth = denoiser.denoise(X, feature_names)
        # X_smooth has same shape as X, with smoothed columns

    Important: Data must be temporally sorted (oldest first) for the
    filter to make sense. The trainer should sort by date before calling.
    """

    def __init__(self, config: DenoiseConfig | None = None) -> None:
        self._config = config or DenoiseConfig()

    @property
    def config(self) -> DenoiseConfig:
        return self._config

    def denoise(
        self,
        X: np.ndarray,
        feature_names: list[str],
    ) -> np.ndarray:
        """Apply S-G smoothing to configured feature columns.

        Args:
            X: Feature array (n_samples, n_features). Modified in-place
               for efficiency, but a copy is returned for safety.
            feature_names: Column names corresponding to X columns.

        Returns:
            Smoothed array (same shape as X). Non-target columns unchanged.
            If too few samples or no matching features, returns X unchanged.
        """
        n_samples, _n_features = X.shape

        if n_samples < self._config.min_samples:
            logger.debug(
                "Skipping S-G denoising: %d samples < min %d",
                n_samples,
                self._config.min_samples,
            )
            return X.copy()

        # Adjust window if larger than sample count
        window = self._config.window_length
        if window > n_samples:
            window = n_samples if n_samples % 2 == 1 else n_samples - 1
        if window < 3:
            return X.copy()

        polyorder = min(self._config.polyorder, window - 1)

        # Import scipy here (deferred — it's a transitive dep via sklearn)
        from scipy.signal import savgol_filter

        X_out = X.copy()
        target_cols = set(self._config.features)
        smoothed_count = 0

        for j, name in enumerate(feature_names):
            if name not in target_cols:
                continue

            col = X_out[:, j]

            # Skip columns that are all NaN
            valid_mask = ~np.isnan(col)
            n_valid = int(valid_mask.sum())
            if n_valid < window:
                continue  # Not enough valid samples for this column

            # Handle NaN: interpolate, smooth, restore NaN positions
            if n_valid < n_samples:
                # Fill NaN with linear interpolation for smoothing
                col_filled = col.copy()
                nans = np.isnan(col_filled)
                if nans.any() and not nans.all():
                    x_valid = np.where(~nans)[0]
                    col_filled[nans] = np.interp(
                        np.where(nans)[0],
                        x_valid,
                        col_filled[x_valid],
                    )
                    smoothed = savgol_filter(col_filled, window, polyorder)
                    # Restore original NaN positions
                    smoothed[nans] = np.nan
                    X_out[:, j] = smoothed
                    smoothed_count += 1
            else:
                X_out[:, j] = savgol_filter(col, window, polyorder)
                smoothed_count += 1

        logger.info(
            "S-G denoised %d/%d target features (window=%d, poly=%d, n=%d)",
            smoothed_count,
            len(target_cols),
            window,
            polyorder,
            n_samples,
        )
        return X_out

    def get_target_indices(self, feature_names: list[str]) -> list[int]:
        """Return column indices that will be denoised."""
        target = set(self._config.features)
        return [j for j, name in enumerate(feature_names) if name in target]
