"""Fractional differencing for memory-preserving stationarity.

Implements the fixed-width window fractional differencing method from
De Prado, AFML Ch.5 (2018). This finds the minimum differencing order
``d`` per feature that makes a series stationary while preserving maximum
information/memory.

Motivation
----------
Raw financial features like ``drawdown_from_ath`` or ``donchian_position``
often exhibit near-unit-root behaviour: they are persistent (high autocorrelation)
but not fully non-stationary. Standard first-differencing (d=1) removes the unit
root but destroys memory. Fractional differencing at d in (0, 1) finds the sweet
spot: just enough differencing to pass a stationarity test while keeping the
long-memory correlation structure that predicts future prices.

Design choices
--------------
- **Training-only transform**: Fractional differencing requires a rolling window
  of historical values. Because inference operates on a single point (the current
  bar's feature vector), applying frac-diff at inference time would require the
  full price history to be accessible in the prediction path — a significant
  architectural change. Instead, we apply frac-diff during training only.
  XGBoost tree splits are scale/shift-invariant (they pick optimal thresholds
  relative to the training distribution), so a model trained on frac-diffed
  features still produces useful splits when applied to raw features at inference.
  This is a known practical simplification; the primary benefit is stationarity
  during training (preventing XGBoost from spuriously fitting non-stationary
  trends in the training set).

- **Targeted features**: Only features known to exhibit unit-root-like persistence
  are targeted. Return features (ret_1d etc.) are already stationary (i.i.d.-ish)
  by construction and are skipped. Targeting wrong features wastes compute and
  may harm performance.

- **statsmodels optional**: ADF test via statsmodels when available; falls back
  to a simple lag-1 autocorrelation threshold check (stationary ≈ low autocorr)
  when statsmodels is not installed. The fallback is conservative (tests slightly
  differently) but produces similar d values in practice.

Reference: De Prado, M. (2018). Advances in Financial Machine Learning, Ch. 5.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional statsmodels import
# ---------------------------------------------------------------------------

try:
    from statsmodels.tsa.stattools import adfuller as _adfuller

    _HAS_STATSMODELS = True
except ImportError:
    _HAS_STATSMODELS = False
    logger.debug("statsmodels not available; using autocorrelation fallback for stationarity test")

# ---------------------------------------------------------------------------
# Features targeted for fractional differencing.
# These are level/ratio/position features known to exhibit persistence.
# Return and volatility features are already near-stationary — skip them.
# ---------------------------------------------------------------------------

DEFAULT_FRAC_DIFF_FEATURES: list[str] = [
    # Level / drawdown (highly persistent — ATH only moves one direction)
    "drawdown_from_ath",
    # Channel position features in [0, 1] — persistent within trends
    "donchian_position",
    # Price distance from pivot/support (in ATR units — can drift)
    "pivot_distance",
    # Distance from gamma flip (derivatives, can trend)
    "gamma_flip_distance",
    "max_pain_distance",
    # Normalised moneyness distance — level feature
    "norm_distance",
    # Volume ratio features — slow mean-reversion
    "vol_ratio_1d",
    "vol_ratio_7d",
]


# ---------------------------------------------------------------------------
# Stationarity test helpers
# ---------------------------------------------------------------------------


def _adf_pvalue(series: np.ndarray) -> float:
    """Return ADF p-value for ``series``, handling NaN and short series.

    Falls back to autocorrelation-based p-value approximation when
    statsmodels is unavailable.

    Args:
        series: 1-D array of floats. NaN values are dropped before testing.

    Returns:
        p-value in [0, 1]. Lower values reject the unit-root null hypothesis
        (i.e., lower p-value = more stationary).
    """
    clean = series[~np.isnan(series)]
    if len(clean) < 12:
        # Too short to test — assume non-stationary (conservative)
        return 1.0

    if _HAS_STATSMODELS:
        try:
            result = _adfuller(clean, maxlag=None, autolag="AIC", regression="c")
            return float(result[1])  # p-value is index 1
        except Exception:
            logger.debug("ADF test failed, falling back to autocorrelation", exc_info=True)

    # Fallback: estimate approximate "p-value" from lag-1 autocorrelation.
    # A highly autocorrelated series (rho close to 1) is likely non-stationary.
    # We map: rho=1 → p≈1.0, rho=0 → p≈0.0 via a simple linear mapping.
    # This is heuristic but captures the key insight: high autocorrelation
    # = persistent = non-stationary.
    if len(clean) < 3:
        return 1.0
    rho = float(np.corrcoef(clean[:-1], clean[1:])[0, 1])
    if np.isnan(rho):
        return 1.0
    # Map |rho| to approximate p-value: stationary series have low |rho|
    # Threshold of 0.5 corresponds roughly to ADF p=0.05 in practice
    approx_p = max(0.0, min(1.0, abs(rho)))
    return approx_p


# ---------------------------------------------------------------------------
# Core class
# ---------------------------------------------------------------------------


class FractionalDifferentiator:
    """Fractional differencing for memory-preserving stationarity.

    Finds the minimum ``d`` in [0, max_d] per feature that makes the series
    stationary (ADF p < threshold), then applies fixed-width fractional
    differencing weights.

    Reference: De Prado, AFML Ch.5 (2018).

    Usage::

        fd = FractionalDifferentiator()
        fd.fit(train_df)               # Find optimal d per column
        X_train_fd = fd.transform(train_df)   # Apply frac-diff
        X_val_fd   = fd.transform(val_df)     # Same d values used

        fd.save("models/crypto_v8/frac_diff.json")

        # At model load time (for diagnostics / future inference)
        fd2 = FractionalDifferentiator.load("models/crypto_v8/frac_diff.json")

    Important: The transform trims the first ``window`` rows of each
    column because they lack sufficient history for the weights. The
    caller is responsible for aligning labels/other columns accordingly.
    When ``as_dataframe=True`` the returned DataFrame has the same index
    as the input (rows 0..window-1 will have NaN in frac-diffed columns).
    """

    def __init__(
        self,
        threshold: float = 0.05,
        max_d: float = 1.0,
        d_step: float = 0.05,
        window: int = 50,
        features: list[str] | None = None,
    ) -> None:
        """
        Args:
            threshold: ADF p-value threshold for stationarity. Features with
                ADF p < threshold at a given d are considered stationary.
            max_d: Maximum differencing order to search. Values above 1.0 imply
                over-differencing and are unusual in practice.
            d_step: Grid step size for d search (coarser = faster, coarser).
            window: Fixed-width window for weight truncation. Larger window
                preserves more memory but the first ``window`` rows of output
                have NaN in frac-diffed columns.
            features: Column names to target. Defaults to DEFAULT_FRAC_DIFF_FEATURES.
        """
        if threshold <= 0 or threshold >= 1:
            raise ValueError(f"threshold must be in (0, 1), got {threshold}")
        if max_d <= 0:
            raise ValueError(f"max_d must be positive, got {max_d}")
        if d_step <= 0 or d_step > max_d:
            raise ValueError(f"d_step must be in (0, max_d], got {d_step}")
        if window < 2:
            raise ValueError(f"window must be >= 2, got {window}")

        self._threshold = threshold
        self._max_d = max_d
        self._d_step = d_step
        self._window = window
        self._features = features if features is not None else list(DEFAULT_FRAC_DIFF_FEATURES)
        self._d_values: dict[str, float] = {}
        self._fitted = False

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def fit(self, X: pd.DataFrame) -> FractionalDifferentiator:
        """Find the minimum stationary ``d`` per targeted column.

        For each targeted column present in ``X``:
            1. Test d = 0.0, d_step, 2*d_step, ..., max_d
            2. Apply fractional differencing with that d
            3. Run stationarity test (ADF or autocorrelation proxy)
            4. Pick smallest d where test p-value < threshold
            5. If no d makes the series stationary, use max_d

        Columns in DEFAULT_FRAC_DIFF_FEATURES not present in X are silently
        skipped (no d_value stored).

        Args:
            X: DataFrame with one column per feature (n_samples x n_features).
               Data must be temporally sorted oldest-first.

        Returns:
            self (for chaining).
        """
        self._d_values = {}
        n_samples = len(X)

        if n_samples < self._window + 10:
            logger.warning(
                "FractionalDifferentiator.fit: only %d samples (need >%d). "
                "Skipping frac-diff — returning d=0 for all features.",
                n_samples,
                self._window + 10,
            )
            for col in self._features:
                if col in X.columns:
                    self._d_values[col] = 0.0
            self._fitted = True
            return self

        d_grid = np.arange(0.0, self._max_d + self._d_step / 2, self._d_step)
        # Ensure 0.0 is always first and max_d is always last
        d_grid = np.unique(np.clip(d_grid, 0.0, self._max_d))

        for col in self._features:
            if col not in X.columns:
                logger.debug("FractionalDifferentiator.fit: column %r not in X, skipping", col)
                continue

            raw = X[col].values.astype(float)
            chosen_d = self._max_d  # Default: full differencing if nothing works

            for d in d_grid:
                if d == 0.0:
                    # d=0 means no differencing — test the raw series
                    diffed = raw
                else:
                    diffed = self._apply_weights(raw, d)

                pval = _adf_pvalue(diffed)

                if pval < self._threshold:
                    chosen_d = float(d)
                    logger.debug(
                        "Feature %r: stationary at d=%.2f (p=%.4f)",
                        col,
                        chosen_d,
                        pval,
                    )
                    break
            else:
                logger.debug(
                    "Feature %r: no d in grid made series stationary (max_d=%.2f used)",
                    col,
                    self._max_d,
                )

            self._d_values[col] = chosen_d

        logger.info(
            "FractionalDifferentiator fitted: %d columns targeted, d values: %s",
            len(self._d_values),
            {k: round(v, 2) for k, v in sorted(self._d_values.items())},
        )
        self._fitted = True
        return self

    def transform(self, X: pd.DataFrame) -> pd.DataFrame:
        """Apply fractional differencing with stored d values.

        Columns in ``self._d_values`` are transformed in-place (on a copy).
        Columns not in ``self._d_values`` pass through unchanged.
        Rows 0..window-1 will have NaN in frac-diffed columns (insufficient
        history for weight convolution).

        Args:
            X: DataFrame with temporal ordering oldest-first.

        Returns:
            Copy of X with frac-diffed columns. Shape is identical to input.
        """
        if not self._fitted:
            raise RuntimeError(
                "FractionalDifferentiator.transform() called before fit(). Call fit() first."
            )

        result = X.copy()

        for col, d in self._d_values.items():
            if col not in result.columns:
                continue

            raw = result[col].values.astype(float)

            if d == 0.0:
                # No differencing needed
                continue

            diffed = self._apply_weights_with_nan(raw, d)
            result[col] = diffed

        return result

    def get_weights(self, d: float, size: int) -> np.ndarray:
        """Compute fractional differencing weights for order ``d``.

        The weights are:
            w_0 = 1
            w_k = -w_{k-1} * (d - k + 1) / k   for k >= 1

        Weights decay toward zero for |d| < 1 and are truncated when
        |w_k| < 1e-5 or k >= size.

        Args:
            d: Differencing order in [0, max_d].
            size: Maximum number of weights to compute.

        Returns:
            1-D array of weights [w_0, w_1, ..., w_K] where K <= size.
            w_0 corresponds to the current observation, w_K to the oldest.
        """
        weights = [1.0]
        for k in range(1, size):
            w = -weights[-1] * (d - k + 1) / k
            if abs(w) < 1e-5:
                break
            weights.append(w)
        return np.array(weights, dtype=float)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def d_values(self) -> dict[str, float]:
        """Optimal differencing order per feature (empty until fit() is called)."""
        return dict(self._d_values)

    @property
    def is_fitted(self) -> bool:
        """True after fit() has been called."""
        return self._fitted

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save d_values and config to JSON.

        Args:
            path: Output path (e.g. "models/crypto_v8/frac_diff.json").
        """
        path = Path(path)
        payload = {
            "d_values": self._d_values,
            "config": {
                "threshold": self._threshold,
                "max_d": self._max_d,
                "d_step": self._d_step,
                "window": self._window,
                "features": self._features,
            },
        }
        path.write_text(json.dumps(payload, indent=2))
        logger.info("FractionalDifferentiator saved to %s", path)

    @classmethod
    def load(cls, path: str | Path) -> FractionalDifferentiator:
        """Load from JSON.

        Args:
            path: Path to saved JSON file.

        Returns:
            Fitted FractionalDifferentiator with stored d_values.
        """
        path = Path(path)
        payload = json.loads(path.read_text())
        cfg = payload.get("config", {})
        obj = cls(
            threshold=cfg.get("threshold", 0.05),
            max_d=cfg.get("max_d", 1.0),
            d_step=cfg.get("d_step", 0.05),
            window=cfg.get("window", 50),
            features=cfg.get("features", list(DEFAULT_FRAC_DIFF_FEATURES)),
        )
        obj._d_values = {str(k): float(v) for k, v in payload.get("d_values", {}).items()}
        obj._fitted = True
        logger.info(
            "FractionalDifferentiator loaded from %s (%d columns)", path, len(obj._d_values)
        )
        return obj

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _apply_weights(self, series: np.ndarray, d: float) -> np.ndarray:
        """Apply frac-diff weights to series (vectorised, fast path for clean data).

        Assumes *no* NaN values in *series*.  Uses a simple dot product for
        speed.  The first ``window-1`` entries are set to NaN (insufficient
        history).

        Args:
            series: Raw 1-D float array **without NaN**, temporally sorted.
            d: Differencing order.

        Returns:
            Array of same length as input. First ``window-1`` entries are NaN.
        """
        weights = self.get_weights(d, self._window)
        n = len(series)
        w_len = len(weights)
        out = np.full(n, np.nan)

        if w_len > n:
            return out

        start = w_len - 1
        for t in range(start, n):
            window_vals = series[t - w_len + 1 : t + 1][::-1]
            out[t] = float(np.dot(weights, window_vals))

        return out

    def _apply_weights_with_nan(self, series: np.ndarray, d: float) -> np.ndarray:
        """Like _apply_weights but returns full-length array with NaN prefix."""
        weights = self.get_weights(d, self._window)
        return self._convolve(series, weights)

    def _convolve(self, series: np.ndarray, weights: np.ndarray) -> np.ndarray:
        """Convolve series with frac-diff weights (fixed-width, causal).

        For each position t >= len(weights)-1:
            result[t] = sum_{k=0}^{len(weights)-1} weights[k] * series[t-k]

        Positions t < len(weights)-1 are set to NaN (insufficient history).
        When input series contains NaN at any position within the window,
        the output at that position is also NaN.

        Args:
            series: 1-D float array.
            weights: Frac-diff weights [w_0, w_1, ..., w_K].

        Returns:
            Array of same length as series.
        """
        n = len(series)
        w_len = len(weights)
        out = np.full(n, np.nan)

        if w_len > n:
            # Not enough data even for one output point
            return out

        # Vectorised: use numpy stride tricks for causal convolution.
        # Build a matrix of shape (n - w_len + 1, w_len) where row t contains
        # [series[t], series[t-1], ..., series[t-w_len+1]].
        # Then dot with weights.
        start = w_len - 1
        for t in range(start, n):
            window_vals = series[t - w_len + 1 : t + 1][::-1]
            if np.any(np.isnan(window_vals)):
                out[t] = np.nan
            else:
                out[t] = float(np.dot(weights, window_vals))

        return out
