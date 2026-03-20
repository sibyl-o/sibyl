"""Derived macro features from FRED series for equities.

Computes rate-of-change, curve dynamics, and regime indicators from
pre-loaded FRED DataFrames (via MacroDataProvider).  Pure computation —
no I/O, no API calls.

Usage:
    calc = MacroFeatureCalculator()
    macro_data = MacroDataProvider().load()
    result = calc.compute(macro_data, as_of_date="2025-06-15")
    features = result.features       # {"DFF_roc_5": 0.02, ...}
    regimes  = result.regime_flags   # {"yield_curve": "inverted", ...}
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# FRED series that participate in ROC computation (subset of the 19 the
# task spec lists; all are available via MacroDataProvider).
ROC_SERIES: list[str] = [
    "DFF",
    "DGS10",
    "DGS2",
    "DGS5",
    "DGS30",
    "VIXCLS",
    "BAMLH0A0HYM2",
    "UNRATE",
    "ICSA",
    "CPIAUCSL",
    "PCEPI",
    "UMCSENT",
    "T10Y2Y",
    "T10Y3M",
    "DCOILWTICO",
    "GOLDAMGBD228NLBM",
    "SP500",
    "NASDAQCOM",
    "WILL5000INDFC",
    # Housing stress (KOL-thesis)
    "MORTGAGE30US",
    "HOUST",
]


@dataclass(frozen=True)
class MacroFeatureConfig:
    """Configuration for macro feature engineering."""

    rate_change_windows: tuple[int, ...] = (5, 21, 63)  # 1w, 1m, 3m
    z_score_lookback: int = 252
    regime_threshold: float = 1.5  # z-score threshold for regime flag


@dataclass
class MacroFeatureSet:
    """Result container for computed macro features."""

    features: dict[str, float] = field(default_factory=dict)
    regime_flags: dict[str, str] = field(default_factory=dict)
    staleness_days: dict[str, int] = field(default_factory=dict)
    n_valid: int = 0


class MacroFeatureCalculator:
    """Compute derived macro features from FRED DataFrames.

    Operates on the ``dict[str, pd.DataFrame]`` produced by
    ``MacroDataProvider.load()``.  Each DataFrame has columns
    ``timestamp`` (tz-aware UTC) and ``value`` (float).
    """

    def __init__(self, config: MacroFeatureConfig | None = None) -> None:
        self.config = config or MacroFeatureConfig()

    # -- public API --------------------------------------------------------

    def compute(
        self,
        macro_data: dict[str, pd.DataFrame],
        as_of_date: str,
    ) -> MacroFeatureSet:
        """Assemble all macro features for a single point in time."""
        result = MacroFeatureSet()
        ts = pd.Timestamp(as_of_date, tz="UTC")

        # Rate-of-change for every ROC_SERIES × window
        roc = self.compute_all_roc(macro_data, as_of_date)
        result.features.update(roc)

        # Yield curve slope
        slope = self.yield_curve_slope(
            macro_data.get("DGS10", pd.DataFrame()),
            macro_data.get("DGS2", pd.DataFrame()),
            ts,
        )
        if slope is not None:
            result.features["yield_curve_slope"] = slope

        # Credit spread
        cs = self.credit_spread(
            macro_data.get("BAMLH0A0HYM2", pd.DataFrame()),
            macro_data.get("DGS10", pd.DataFrame()),
            ts,
        )
        if cs is not None:
            result.features["credit_spread"] = cs

        # Regime flags
        if slope is not None:
            lookback = self.config.z_score_lookback
            dgs10_arr = self._history(
                macro_data.get("DGS10", pd.DataFrame()),
                ts,
                lookback,
            )
            dgs2_arr = self._history(
                macro_data.get("DGS2", pd.DataFrame()),
                ts,
                lookback,
            )
            if dgs10_arr is not None and dgs2_arr is not None:
                min_len = min(len(dgs10_arr), len(dgs2_arr))
                slope_history = dgs10_arr[-min_len:] - dgs2_arr[-min_len:]
                result.regime_flags["yield_curve"] = self.regime_indicator(slope, slope_history)

        if cs is not None:
            cs_arr = self._history(
                macro_data.get("BAMLH0A0HYM2", pd.DataFrame()),
                ts,
                self.config.z_score_lookback,
            )
            if cs_arr is not None:
                result.regime_flags["credit"] = self.regime_indicator(cs, cs_arr)

        # Staleness
        for sid in ROC_SERIES:
            df = macro_data.get(sid)
            if df is not None and not df.empty:
                last_ts = self._filter_as_of(df, ts)
                if last_ts is not None and not last_ts.empty:
                    last_date = pd.Timestamp(last_ts["timestamp"].iloc[-1])
                    delta = (ts - last_date).days
                    result.staleness_days[sid] = max(delta, 0)

        result.n_valid = len(result.features)
        return result

    def compute_all_roc(
        self,
        macro_data: dict[str, pd.DataFrame],
        as_of_date: str,
    ) -> dict[str, float]:
        """Compute rate-of-change for all ROC_SERIES across all windows."""
        ts = pd.Timestamp(as_of_date, tz="UTC")
        out: dict[str, float] = {}
        for sid in ROC_SERIES:
            df = macro_data.get(sid)
            if df is None or df.empty:
                continue
            for w in self.config.rate_change_windows:
                val = self.rate_of_change(df, w, ts)
                if val is not None:
                    out[f"{sid}_roc_{w}"] = val
        return out

    # -- individual feature methods ----------------------------------------

    def rate_of_change(
        self,
        series: pd.DataFrame,
        window: int,
        as_of: pd.Timestamp | None = None,
    ) -> float | None:
        """(current - prior) / abs(prior) for a given lookback window."""
        filtered = self._filter_as_of(series, as_of) if as_of is not None else series
        if filtered is None or len(filtered) < window + 1:
            return None
        current = float(filtered["value"].iloc[-1])
        prior = float(filtered["value"].iloc[-window - 1])
        if prior == 0.0:
            return None
        return (current - prior) / abs(prior)

    def yield_curve_slope(
        self,
        dgs10: pd.DataFrame,
        dgs2: pd.DataFrame,
        as_of: pd.Timestamp | None = None,
    ) -> float | None:
        """DGS10 - DGS2 (negative = inverted curve)."""
        v10 = self._latest(dgs10, as_of)
        v2 = self._latest(dgs2, as_of)
        if v10 is None or v2 is None:
            return None
        return v10 - v2

    def credit_spread(
        self,
        hy: pd.DataFrame,
        treasury: pd.DataFrame,
        as_of: pd.Timestamp | None = None,
    ) -> float | None:
        """HY spread minus treasury (BAMLH0A0HYM2 - DGS10)."""
        hy_val = self._latest(hy, as_of)
        tr_val = self._latest(treasury, as_of)
        if hy_val is None or tr_val is None:
            return None
        return hy_val - tr_val

    def regime_indicator(self, value: float, history: np.ndarray) -> str:
        """Classify regime based on z-score of value vs history.

        Returns ``"stress"`` if z > threshold, ``"expansion"`` if z < -threshold,
        else ``"normal"``.
        """
        arr = np.asarray(history, dtype=float)
        arr = arr[np.isfinite(arr)]
        if len(arr) < 2:
            return "normal"
        mu = float(np.mean(arr))
        sigma = float(np.std(arr, ddof=1))
        if sigma < 1e-12:
            return "normal"
        z = (value - mu) / sigma
        if z > self.config.regime_threshold:
            return "stress"
        if z < -self.config.regime_threshold:
            return "expansion"
        return "normal"

    # -- private helpers ---------------------------------------------------

    def _latest(self, df: pd.DataFrame, as_of: pd.Timestamp | None) -> float | None:
        """Get most recent value at or before as_of."""
        filtered = self._filter_as_of(df, as_of)
        if filtered is None or filtered.empty:
            return None
        return float(filtered["value"].iloc[-1])

    def _history(
        self,
        df: pd.DataFrame,
        as_of: pd.Timestamp,
        lookback: int,
    ) -> np.ndarray | None:
        """Get last ``lookback`` values as numpy array."""
        filtered = self._filter_as_of(df, as_of)
        if filtered is None or filtered.empty:
            return None
        vals = filtered["value"].values.astype(float)
        return np.asarray(vals[-lookback:] if len(vals) >= lookback else vals)

    @staticmethod
    def _filter_as_of(
        df: pd.DataFrame,
        as_of: pd.Timestamp | None,
    ) -> pd.DataFrame | None:
        """Filter DataFrame to rows at or before ``as_of``."""
        if df is None or df.empty:
            return None
        if as_of is None:
            return df
        ts = pd.Timestamp(as_of)
        if "timestamp" not in df.columns:
            return None
        # Handle timezone alignment
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        return filtered if not filtered.empty else None
