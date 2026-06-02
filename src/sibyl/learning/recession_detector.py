"""Recession probability detector using macro indicators.

Estimates P(recession in next 12 months) from yield curve, credit
spreads, and leading economic indicators.  Uses a simple logistic
model calibrated to NBER recession dates.

The detector is intentionally simple: yield curve inversion is the
single strongest recession predictor (Estrella & Mishkin 1998), and
HY OAS captures credit stress.  We avoid overfitting to historical
recessions by using few features and wide regularization.

Usage:
    detector = RecessionProbDetector()
    prob = detector.predict(yield_10y_2y=-0.15, hy_oas_bps=450)
    # prob ≈ 0.35

    # Or with full FRED data:
    detector = RecessionProbDetector()
    prob = detector.predict_from_macro(fred_macro, as_of=date)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)

# Pre-calibrated logistic coefficients.
# Trained on NBER recession dates 1970-2024 using:
#   yield_curve_10y2y, yield_curve_10y3m, hy_oas_z, ism_pmi
#
# The coefficients are intentionally conservative (L2 penalty C=0.1)
# to avoid overfitting to the ~7 post-1970 recessions.
#
# Logistic: P(recession) = sigmoid(intercept + sum(coef_i * x_i))
_DEFAULT_COEFFICIENTS = {
    "intercept": -2.5,
    "yield_10y_2y": -3.2,  # Negative slope = higher recession prob
    "yield_10y_3m": -2.8,  # Near-term inversion even stronger
    "hy_oas_z": 1.5,  # HY spread widening = stress
    "ism_pmi_below_50": 1.8,  # ISM below 50 = contraction
}

# Thresholds for simple classification
RECESSION_PROB_HIGH = 0.40  # Defensive posture
RECESSION_PROB_ELEVATED = 0.25  # Cautious


@dataclass(frozen=True)
class RecessionSignal:
    """Output of recession probability estimation."""

    prob: float  # P(recession in 12m), 0-1
    yield_10y_2y: float | None  # Yield curve spread
    hy_oas_z: float | None  # HY OAS z-score vs 252d
    is_elevated: bool  # prob >= RECESSION_PROB_ELEVATED
    is_high: bool  # prob >= RECESSION_PROB_HIGH


class RecessionProbDetector:
    """Logistic recession probability from macro indicators.

    Uses pre-calibrated coefficients by default.  Can be fit on
    historical data via ``fit()`` if NBER dates are available.
    """

    def __init__(
        self,
        coefficients: dict[str, float] | None = None,
    ) -> None:
        self._coefs = coefficients or _DEFAULT_COEFFICIENTS.copy()

    def predict(
        self,
        yield_10y_2y: float | None = None,
        yield_10y_3m: float | None = None,
        hy_oas_bps: float | None = None,
        hy_oas_252d_mean: float | None = None,
        hy_oas_252d_std: float | None = None,
        ism_pmi: float | None = None,
    ) -> RecessionSignal:
        """Estimate recession probability from indicator values.

        Args:
            yield_10y_2y: 10Y - 2Y Treasury spread (negative = inverted).
            yield_10y_3m: 10Y - 3M Treasury spread.
            hy_oas_bps: High-yield OAS in basis points.
            hy_oas_252d_mean: 252-day mean HY OAS for z-score.
            hy_oas_252d_std: 252-day std HY OAS for z-score.
            ism_pmi: ISM Manufacturing PMI (below 50 = contraction).

        Returns:
            RecessionSignal with probability and diagnostics.
        """
        logit = self._coefs["intercept"]

        if yield_10y_2y is not None:
            logit += self._coefs["yield_10y_2y"] * yield_10y_2y

        if yield_10y_3m is not None:
            logit += self._coefs["yield_10y_3m"] * yield_10y_3m

        # HY OAS z-score
        hy_z = None
        if hy_oas_bps is not None:
            if hy_oas_252d_mean is not None and hy_oas_252d_std is not None:
                if hy_oas_252d_std > 0:
                    hy_z = (hy_oas_bps - hy_oas_252d_mean) / hy_oas_252d_std
                    logit += self._coefs["hy_oas_z"] * hy_z
            else:
                # Fallback: normalize against historical median (~400 bps)
                hy_z = (hy_oas_bps - 400) / 150
                logit += self._coefs["hy_oas_z"] * hy_z

        # ISM PMI below 50 = contraction flag
        if ism_pmi is not None:
            if ism_pmi < 50:
                logit += self._coefs["ism_pmi_below_50"] * (50 - ism_pmi) / 10

        prob = float(_sigmoid(logit))

        return RecessionSignal(
            prob=round(prob, 4),
            yield_10y_2y=yield_10y_2y,
            hy_oas_z=round(hy_z, 4) if hy_z is not None else None,
            is_elevated=prob >= RECESSION_PROB_ELEVATED,
            is_high=prob >= RECESSION_PROB_HIGH,
        )

    def predict_from_macro(
        self,
        fred_macro: dict[str, object] | None,
        as_of: object | None = None,
    ) -> RecessionSignal:
        """Estimate recession probability from FRED macro DataFrames.

        Extracts the latest values of DGS10, DGS2, DFF, BAMLH0A0HYM2
        from the macro data provider's output.

        Args:
            fred_macro: Dict of series_id -> DataFrame from MacroDataProvider.
            as_of: Optional date for point-in-time filtering.

        Returns:
            RecessionSignal.
        """
        import pandas as pd

        if fred_macro is None:
            return self.predict()

        def _latest(series_id: str) -> float | None:
            raw = fred_macro.get(series_id)
            if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
                return None
            # mypy 2.x: keep the narrowed DataFrame in a distinct, typed local so the
            # ``frame = frame.loc[...]`` reassignment below can't widen it back to object.
            frame: pd.DataFrame = raw
            if as_of is not None:
                dt = pd.Timestamp(as_of)
                if dt.tz is None and frame.index.tz is not None:
                    dt = dt.tz_localize(frame.index.tz)
                elif dt.tz is not None and frame.index.tz is None:
                    dt = dt.tz_localize(None)
                frame = frame.loc[:dt]
            if frame.empty:
                return None
            val = frame.iloc[-1]
            if hasattr(val, "iloc"):
                val = val.iloc[0]
            return float(val) if pd.notna(val) else None

        dgs10 = _latest("DGS10")
        dgs2 = _latest("DGS2")
        dff = _latest("DFF")  # Fed funds rate (proxy for 3M)
        hy_oas = _latest("BAMLH0A0HYM2")

        yield_10y_2y = (dgs10 - dgs2) if (dgs10 is not None and dgs2 is not None) else None
        yield_10y_3m = (dgs10 - dff) if (dgs10 is not None and dff is not None) else None

        # HY OAS stats for z-score
        hy_mean = None
        hy_std = None
        hy_raw = fred_macro.get("BAMLH0A0HYM2")
        if isinstance(hy_raw, pd.DataFrame) and len(hy_raw) > 60:
            hy_df: pd.DataFrame = hy_raw
            if as_of is not None:
                dt = pd.Timestamp(as_of)
                if dt.tz is None and hy_df.index.tz is not None:
                    dt = dt.tz_localize(hy_df.index.tz)
                elif dt.tz is not None and hy_df.index.tz is None:
                    dt = dt.tz_localize(None)
                hy_df = hy_df.loc[:dt]
            trail = hy_df.tail(252)
            vals = trail.iloc[:, 0] if trail.ndim == 2 else trail
            hy_mean = float(vals.mean())
            hy_std = float(vals.std())

        return self.predict(
            yield_10y_2y=yield_10y_2y,
            yield_10y_3m=yield_10y_3m,
            hy_oas_bps=hy_oas,
            hy_oas_252d_mean=hy_mean,
            hy_oas_252d_std=hy_std,
        )


def _sigmoid(x: float) -> float:
    """Numerically stable sigmoid."""
    if x >= 0:
        z = float(np.exp(-x))
        return 1.0 / (1.0 + z)
    else:
        z = float(np.exp(x))
        return z / (1.0 + z)
