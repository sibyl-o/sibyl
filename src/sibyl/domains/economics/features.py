"""Economics feature extractor for prediction model.

Extracts features from FRED macro data and economic calendar events
for predicting Fed rate decisions, CPI readings, GDP, and payrolls.

Unlike the crypto extractor which works on OHLCV price data, this
extractor operates on macro time series: Fed funds rate, yields,
VIX, and economic calendar proximity.

Feature groups:
    - Rates (5): fed_funds_rate, yield_10y, yield_2y, yield_curve, rate_momentum
    - Volatility (3): vix, vix_change_7d, vix_level (categorical)
    - Calendar (4): days_to_fomc, is_fomc_week, days_to_cpi, post_fomc_hours
    - Trend (3): dxy, dxy_change_30d, rate_trend_90d
    - Consensus (2): prior_value, surprise_direction

Total: 17 features
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd


class EconomicsFeatureExtractor:
    """Extract features from macro data for economics predictions."""

    def extract(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
        *,
        prior_value: float | None = None,
        prior_surprise: float | None = None,
    ) -> dict[str, float]:
        """Extract features at a point in time.

        Args:
            macro: Dict of FRED series_id -> DataFrame(timestamp, value).
            as_of: Point in time for feature extraction.
            prior_value: Previous release value for the indicator.
            prior_surprise: Direction of last surprise (+1/-1/0).

        Returns:
            Dict of feature_name -> value.
        """
        features = self._empty_features()

        # --- Rates features (5) ---
        features.update(self._rates_features(macro, as_of))

        # --- Volatility features (3) ---
        features.update(self._volatility_features(macro, as_of))

        # --- Calendar features (4) ---
        features.update(self._calendar_features(as_of))

        # --- Trend features (3) ---
        features.update(self._trend_features(macro, as_of))

        # --- Consensus features (2) ---
        features.update(self._consensus_features(prior_value, prior_surprise))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of all feature names."""
        return list(self._empty_features().keys())

    def _empty_features(self) -> dict[str, float]:
        """Return dict of all features set to NaN."""
        names = [
            # Rates
            "fed_funds_rate", "yield_10y", "yield_2y", "yield_curve",
            "rate_momentum",
            # Volatility
            "vix", "vix_change_7d", "vix_level",
            # Calendar
            "days_to_fomc", "is_fomc_week", "days_to_cpi", "post_fomc_hours",
            # Trend
            "dxy", "dxy_change_30d", "rate_trend_90d",
            # Consensus
            "prior_value", "surprise_direction",
        ]
        return {n: float("nan") for n in names}

    def _latest_value(
        self,
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime,
    ) -> float | None:
        """Get the latest value for a FRED series at or before as_of."""
        if macro is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        if filtered.empty:
            return None
        return float(filtered["value"].iloc[-1])

    def _change_value(
        self,
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime,
        lookback: int,
    ) -> float | None:
        """Get the change in a FRED series over lookback observations."""
        if macro is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        if len(filtered) < lookback + 1:
            return None
        return float(filtered["value"].iloc[-1]) - float(filtered["value"].iloc[-lookback - 1])

    def _rates_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Fed funds rate, yields, yield curve, rate momentum."""
        features: dict[str, float] = {
            "fed_funds_rate": float("nan"),
            "yield_10y": float("nan"),
            "yield_2y": float("nan"),
            "yield_curve": float("nan"),
            "rate_momentum": float("nan"),
        }
        if macro is None:
            return features

        ff = self._latest_value(macro, "DFF", as_of)
        if ff is not None:
            features["fed_funds_rate"] = ff

        y10 = self._latest_value(macro, "DGS10", as_of)
        if y10 is not None:
            features["yield_10y"] = y10

        y2 = self._latest_value(macro, "DGS2", as_of)
        if y2 is not None:
            features["yield_2y"] = y2

        if y10 is not None and y2 is not None:
            features["yield_curve"] = y10 - y2

        # Rate momentum: change in fed funds rate over ~30 business days
        ff_change = self._change_value(macro, "DFF", as_of, 20)
        if ff_change is not None:
            features["rate_momentum"] = ff_change

        return features

    def _volatility_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """VIX level, change, and categorical regime."""
        features: dict[str, float] = {
            "vix": float("nan"),
            "vix_change_7d": float("nan"),
            "vix_level": float("nan"),
        }
        if macro is None:
            return features

        vix = self._latest_value(macro, "VIXCLS", as_of)
        if vix is not None:
            features["vix"] = vix
            # Categorical: 0=low(<15), 1=normal(15-25), 2=elevated(25-35), 3=high(>35)
            if vix < 15:
                features["vix_level"] = 0.0
            elif vix < 25:
                features["vix_level"] = 1.0
            elif vix < 35:
                features["vix_level"] = 2.0
            else:
                features["vix_level"] = 3.0

        vix_change = self._change_value(macro, "VIXCLS", as_of, 5)
        if vix_change is not None:
            features["vix_change_7d"] = vix_change

        return features

    def _calendar_features(self, as_of: datetime) -> dict[str, float]:
        """FOMC/CPI calendar proximity features.

        Reuses the shared calendar module.
        """
        from sibyl.domains.shared.calendar import (
            days_until_next_cpi,
            days_until_next_fomc,
            hours_since_last_fomc,
            is_fomc_week,
        )

        return {
            "days_to_fomc": float(days_until_next_fomc(as_of)),
            "is_fomc_week": 1.0 if is_fomc_week(as_of) else 0.0,
            "days_to_cpi": float(days_until_next_cpi(as_of)),
            "post_fomc_hours": hours_since_last_fomc(as_of),
        }

    def _trend_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Dollar index trend and rate trend."""
        features: dict[str, float] = {
            "dxy": float("nan"),
            "dxy_change_30d": float("nan"),
            "rate_trend_90d": float("nan"),
        }
        if macro is None:
            return features

        dxy = self._latest_value(macro, "DTWEXBGS", as_of)
        if dxy is not None:
            features["dxy"] = dxy

        dxy_change = self._change_value(macro, "DTWEXBGS", as_of, 20)
        if dxy_change is not None:
            features["dxy_change_30d"] = dxy_change

        # Rate trend: linear slope of fed funds rate over ~90 business days
        if macro is not None:
            df = macro.get("DFF")
            if df is not None and not df.empty:
                ts = pd.Timestamp(as_of)
                if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
                    if ts.tzinfo is None:
                        ts = ts.tz_localize(df["timestamp"].dt.tz)
                elif ts.tzinfo is not None:
                    ts = ts.tz_localize(None)
                filtered = df[df["timestamp"] <= ts]
                if len(filtered) >= 60:
                    vals = filtered["value"].iloc[-60:].values.astype(float)
                    x = np.arange(len(vals), dtype=float)
                    if np.std(vals) > 1e-10:
                        features["rate_trend_90d"] = float(np.corrcoef(x, vals)[0, 1])
                    else:
                        features["rate_trend_90d"] = 0.0

        return features

    def _consensus_features(
        self,
        prior_value: float | None,
        prior_surprise: float | None,
    ) -> dict[str, float]:
        """Prior release value and surprise direction."""
        features: dict[str, float] = {
            "prior_value": float("nan"),
            "surprise_direction": float("nan"),
        }

        if prior_value is not None:
            features["prior_value"] = prior_value
        if prior_surprise is not None:
            features["surprise_direction"] = prior_surprise

        return features
