"""Time series imputation engine for financial data.

Handles market closures, missing ticks, and irregular sampling with
multiple imputation strategies (forward fill, interpolation, seasonal
decomposition, and adaptive gap-aware selection).

Usage:
    imputer = TimeSeriesImputer()
    result = imputer.impute(prices)
    print(f"Imputed {result.n_imputed} of {len(prices)} values")
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ImputationConfig:
    """Configuration for time series imputation."""

    method: str = "adaptive"  # "adaptive", "ffill", "interpolate", "seasonal"
    max_gap: int = 5  # max consecutive NaN to impute
    seasonal_period: int | None = None
    interpolation_method: str = "cubic"  # "linear" or "cubic"
    market_hours_only: bool = True


@dataclass
class ImputationResult:
    """Result of an imputation operation."""

    data: np.ndarray
    mask: np.ndarray  # True where imputed
    n_imputed: int
    n_original: int
    imputation_quality: float  # 0-1 confidence in imputation
    method_used: str


class TimeSeriesImputer:
    """Gap-aware time series imputer for financial data.

    Supports forward fill, linear/cubic interpolation, seasonal
    decomposition, and an adaptive mode that selects the best method
    per gap based on gap length and data characteristics.
    """

    def __init__(self, config: ImputationConfig | None = None) -> None:
        self.config = config or ImputationConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def impute(
        self,
        data: np.ndarray,
        timestamps: np.ndarray | None = None,
    ) -> ImputationResult:
        """Impute missing values in *data*.

        Parameters
        ----------
        data:
            1-D float array.  NaN marks missing values.
        timestamps:
            Optional parallel array of timestamps (unused today but
            reserved for future market-hours filtering).

        Returns
        -------
        ImputationResult with imputed data, mask, counts and quality.
        """
        data = np.asarray(data, dtype=np.float64).copy()
        nan_mask = np.isnan(data)

        if not nan_mask.any():
            return ImputationResult(
                data=data,
                mask=np.zeros(len(data), dtype=bool),
                n_imputed=0,
                n_original=len(data),
                imputation_quality=1.0,
                method_used="none",
            )

        original = data.copy()

        method = self.config.method
        if method == "adaptive":
            filled = self.adaptive_impute(data)
            method_label = "adaptive"
        elif method == "ffill":
            filled = self.forward_fill(data)
            method_label = "ffill"
        elif method == "interpolate":
            filled = self.interpolate(data, self.config.interpolation_method)
            method_label = f"interpolate_{self.config.interpolation_method}"
        elif method == "seasonal":
            period = self.config.seasonal_period or self._detect_period(data)
            filled = self.seasonal_decompose(data, period)
            method_label = "seasonal"
        else:
            raise ValueError(f"Unknown imputation method: {method}")

        # Enforce max_gap: revert gaps longer than max_gap back to NaN
        gaps = self._detect_gaps(nan_mask)
        for start, end in gaps:
            gap_len = end - start
            if gap_len > self.config.max_gap:
                filled[start:end] = np.nan

        imputed_mask = nan_mask & ~np.isnan(filled)
        n_imputed = int(imputed_mask.sum())
        n_original = int((~nan_mask).sum())

        # All-NaN with no imputation → quality 0
        if n_original == 0 and n_imputed == 0:
            quality = 0.0
        else:
            quality = self._quality_score(original, filled, imputed_mask)

        logger.debug(
            "imputation_complete",
            method=method_label,
            n_imputed=n_imputed,
            n_original=n_original,
            quality=round(quality, 4),
        )

        return ImputationResult(
            data=filled,
            mask=imputed_mask,
            n_imputed=n_imputed,
            n_original=n_original,
            imputation_quality=quality,
            method_used=method_label,
        )

    # ------------------------------------------------------------------
    # Imputation methods
    # ------------------------------------------------------------------

    def forward_fill(self, data: np.ndarray) -> np.ndarray:
        """Replace NaN with last non-NaN value.  Leading NaN stay."""
        out = data.copy()
        last_valid = np.nan
        for i in range(len(out)):
            if np.isnan(out[i]):
                out[i] = last_valid
            else:
                last_valid = out[i]
        return out

    def interpolate(self, data: np.ndarray, method: str = "linear") -> np.ndarray:
        """Interpolate NaN gaps.

        ``linear`` uses numpy interp; ``cubic`` uses a simple
        piecewise-cubic Hermite approach (falling back to linear for
        very short spans).
        """
        out = data.copy()
        valid = ~np.isnan(out)
        if valid.sum() < 2:
            return out

        indices = np.arange(len(out))
        valid_idx = indices[valid]
        valid_vals = out[valid]

        if method == "cubic" and len(valid_idx) >= 4:
            out = self._cubic_interpolate(indices, valid_idx, valid_vals)
        else:
            # numpy linear interp — only fills interior gaps
            out[~valid] = np.interp(indices[~valid], valid_idx, valid_vals)

        return out

    def seasonal_decompose(self, data: np.ndarray, period: int) -> np.ndarray:
        """Simple seasonal decomposition to fill gaps.

        Computes per-position-in-period seasonal averages and a linear
        trend from non-NaN points, then fills NaN with trend + seasonal.
        """
        if period < 2:
            return self.interpolate(data, "linear")

        out = data.copy()
        n = len(out)

        # 1. Compute seasonal component from non-NaN values
        seasonal = np.zeros(period)
        counts = np.zeros(period)
        for i in range(n):
            if not np.isnan(out[i]):
                seasonal[i % period] += out[i]
                counts[i % period] += 1

        safe_counts = np.where(counts > 0, counts, 1)
        seasonal = seasonal / safe_counts
        grand_mean = np.nanmean(out) if not np.all(np.isnan(out)) else 0.0
        seasonal = seasonal - grand_mean  # centre the seasonal

        # For positions with no observations, zero the seasonal
        seasonal[counts == 0] = 0.0

        # 2. Deseasonalised trend via linear interp
        deseasonalised = np.full(n, np.nan)
        for i in range(n):
            if not np.isnan(out[i]):
                deseasonalised[i] = out[i] - seasonal[i % period]

        valid = ~np.isnan(deseasonalised)
        if valid.sum() >= 2:
            indices = np.arange(n)
            trend = np.interp(indices, indices[valid], deseasonalised[valid])
        elif valid.sum() == 1:
            trend = np.full(n, deseasonalised[valid][0])
        else:
            trend = np.full(n, 0.0)

        # 3. Reconstruct missing
        for i in range(n):
            if np.isnan(out[i]):
                out[i] = trend[i] + seasonal[i % period]

        return out

    def adaptive_impute(self, data: np.ndarray) -> np.ndarray:
        """Choose method per gap based on gap length.

        - Gap 1-2  -> linear interpolation
        - Gap 3-max_gap -> cubic (falls back to linear if < 4 anchors)
        - Gap > max_gap -> forward fill (will be reverted by impute())
        - If seasonal_period set -> use seasonal for medium+ gaps
        """
        out = data.copy()
        nan_mask = np.isnan(out)
        gaps = self._detect_gaps(nan_mask)

        if not gaps:
            return out

        period = self.config.seasonal_period or self._detect_period(data)
        use_seasonal = period >= 2 and not np.all(np.isnan(data))

        for start, end in gaps:
            gap_len = end - start

            if gap_len <= 2:
                segment = self.interpolate(out, "linear")
                out[start:end] = segment[start:end]
            elif gap_len <= self.config.max_gap:
                if use_seasonal:
                    segment = self.seasonal_decompose(out, period)
                else:
                    segment = self.interpolate(out, "cubic")
                out[start:end] = segment[start:end]
            else:
                # Forward-fill for over-long gaps (impute() will revert)
                segment = self.forward_fill(out)
                out[start:end] = segment[start:end]

        return out

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _detect_gaps(
        self,
        nan_or_data: np.ndarray,
    ) -> list[tuple[int, int]]:
        """Find (start, end) of consecutive NaN runs.

        Accepts either a boolean NaN mask or a float data array.
        """
        arr = np.asarray(nan_or_data)
        if arr.dtype != bool:
            mask = np.isnan(arr)
        else:
            mask = arr

        if len(mask) == 0:
            return []

        gaps: list[tuple[int, int]] = []
        in_gap = False
        gap_start = 0

        for i in range(len(mask)):
            if mask[i] and not in_gap:
                gap_start = i
                in_gap = True
            elif not mask[i] and in_gap:
                gaps.append((gap_start, i))
                in_gap = False

        if in_gap:
            gaps.append((gap_start, len(mask)))

        return gaps

    def _quality_score(
        self,
        original: np.ndarray,
        imputed: np.ndarray,
        mask: np.ndarray,
    ) -> float:
        """Score imputation quality in [0, 1].

        Measures how consistent imputed values are with the surrounding
        non-NaN values.  Higher is better.
        """
        if not mask.any():
            return 1.0

        valid = ~np.isnan(original)
        if valid.sum() < 2:
            return 0.0

        # Build a linear baseline from the original non-NaN points
        indices = np.arange(len(original))
        valid_idx = indices[valid]
        valid_vals = original[valid]
        baseline = np.interp(indices, valid_idx, valid_vals)

        data_range = float(np.ptp(valid_vals))
        if data_range == 0:
            # Constant series — any imputation that matches is perfect
            diffs = np.abs(imputed[mask] - valid_vals[0])
            if np.all(diffs < 1e-12):
                return 1.0
            return 0.0

        deviations = np.abs(imputed[mask] - baseline[mask]) / data_range
        score = float(1.0 - np.clip(np.mean(deviations), 0.0, 1.0))
        return score

    def _cubic_interpolate(
        self,
        xi: np.ndarray,
        xp: np.ndarray,
        fp: np.ndarray,
    ) -> np.ndarray:
        """Simple monotone piecewise-cubic (Fritsch-Carlson style).

        Falls back to linear for segments with fewer than 4 anchors.
        """
        out = np.empty(len(xi), dtype=np.float64)
        out[:] = np.nan

        # Place known values
        for j, idx in enumerate(xp):
            out[idx] = fp[j]

        if len(xp) < 4:
            # Not enough points for cubic — use linear
            nan_mask = np.isnan(out)
            out[nan_mask] = np.interp(xi[nan_mask], xp, fp)
            return out

        # Compute slopes
        n = len(xp)
        dx = np.diff(xp.astype(np.float64))
        dy = np.diff(fp)
        slopes = dy / np.where(dx != 0, dx, 1.0)

        # Hermite tangents (average of adjacent slopes, zero at extrema)
        tangents = np.zeros(n)
        for k in range(1, n - 1):
            if slopes[k - 1] * slopes[k] > 0:
                tangents[k] = 0.5 * (slopes[k - 1] + slopes[k])
            else:
                tangents[k] = 0.0
        tangents[0] = slopes[0]
        tangents[-1] = slopes[-1]

        # Evaluate
        for i in range(len(xi)):
            x = float(xi[i])
            if x <= xp[0]:
                out[i] = fp[0]
            elif x >= xp[-1]:
                out[i] = fp[-1]
            else:
                # Find interval
                seg = int(np.searchsorted(xp, x, side="right")) - 1
                seg = min(seg, n - 2)
                h = float(dx[seg])
                if h == 0:
                    out[i] = fp[seg]
                    continue
                t = (x - float(xp[seg])) / h
                # Hermite basis
                h00 = 2 * t**3 - 3 * t**2 + 1
                h10 = t**3 - 2 * t**2 + t
                h01 = -2 * t**3 + 3 * t**2
                h11 = t**3 - t**2
                out[i] = (
                    h00 * fp[seg]
                    + h10 * h * tangents[seg]
                    + h01 * fp[seg + 1]
                    + h11 * h * tangents[seg + 1]
                )

        return out

    @staticmethod
    def _detect_period(data: np.ndarray) -> int:
        """Auto-detect seasonal period via autocorrelation.

        Returns 0 if no clear period detected.
        """
        valid = data[~np.isnan(data)]
        if len(valid) < 10:
            return 0

        centered = valid - np.mean(valid)
        var = np.dot(centered, centered)
        if var == 0:
            return 0

        max_lag = min(len(centered) // 2, 100)
        best_lag = 0
        best_corr = 0.0

        for lag in range(2, max_lag):
            corr = float(np.dot(centered[:-lag], centered[lag:]) / var)
            if corr > best_corr:
                best_corr = corr
                best_lag = lag

        if best_corr > 0.3:
            return best_lag
        return 0
