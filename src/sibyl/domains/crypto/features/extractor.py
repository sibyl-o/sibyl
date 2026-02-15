"""Crypto feature extractor for ML model training.

Computes ~28 features from OHLCV price data for a given point in time.

Feature groups:
    - Momentum (8): returns at 1h, 4h, 1d, 3d, 7d, 14d, 30d, 90d
    - Volatility (6): realized vol at multiple timeframes, vol-of-vol, Parkinson
    - Volume (4): volume ratios, trend, relative volume
    - Contract-specific (4): moneyness, TTE, normalized distance, iv-rv gap
    - Regime (3): RSI, trend strength, drawdown from ATH
    - Calendar (3): hour-of-day, day-of-week, month

Usage:
    extractor = CryptoFeatureExtractor()
    features = extractor.extract(price_df, metadata, as_of)
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata


def _ensure_ts(dt: datetime, series: pd.Series) -> pd.Timestamp:
    """Create a pd.Timestamp comparable to a Series' timezone."""
    ts = pd.Timestamp(dt)
    series_tz = getattr(series.dt, "tz", None)
    if series_tz is not None and ts.tzinfo is None:
        ts = ts.tz_localize(series_tz)
    elif series_tz is None and ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts


class CryptoFeatureExtractor:
    """Extract features from crypto OHLCV data for ML prediction."""

    def extract(
        self,
        prices: pd.DataFrame,
        metadata: ContractMetadata,
        as_of: datetime,
    ) -> dict[str, float]:
        """Extract features at a point in time.

        Args:
            prices: OHLCV DataFrame with columns: timestamp, open, high, low, close, volume.
                    Must be sorted by timestamp ascending.
            metadata: Parsed contract metadata (strike, expiry, etc.).
            as_of: Point in time for feature extraction.

        Returns:
            Dict of feature_name → value. Missing features are NaN.
        """
        features: dict[str, float] = {}

        # Filter to data available at as_of
        as_of_ts = _ensure_ts(as_of, prices["timestamp"])
        df = prices[prices["timestamp"] <= as_of_ts].copy()

        if len(df) < 2:
            return self._empty_features()

        close = df["close"].values
        high = df["high"].values
        low = df["low"].values
        volume = df["volume"].values
        current_price = float(close[-1])

        # --- Momentum features (8) ---
        features.update(self._momentum_features(close))

        # --- Volatility features (6) ---
        features.update(self._volatility_features(close, high, low))

        # --- Volume features (4) ---
        features.update(self._volume_features(volume))

        # --- Contract-specific features (4) ---
        features.update(self._contract_features(current_price, metadata, as_of))

        # --- Regime features (3) ---
        features.update(self._regime_features(close))

        # --- Calendar features (3) ---
        features.update(self._calendar_features(as_of))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of all feature names."""
        return list(self._empty_features().keys())

    def _empty_features(self) -> dict[str, float]:
        """Return dict of all features set to NaN."""
        names = [
            # Momentum
            "ret_1h", "ret_4h", "ret_1d", "ret_3d",
            "ret_7d", "ret_14d", "ret_30d", "ret_90d",
            # Volatility
            "vol_1d", "vol_7d", "vol_30d", "vol_90d",
            "vol_of_vol", "parkinson_vol",
            # Volume
            "vol_ratio_1d", "vol_ratio_7d", "vol_trend", "relative_volume",
            # Contract-specific
            "moneyness", "tte_days", "norm_distance", "iv_rv_gap",
            # Regime
            "rsi_14", "trend_strength", "drawdown_from_ath",
            # Calendar
            "hour_sin", "dow_sin", "month_sin",
        ]
        return {n: float("nan") for n in names}

    # --- Feature group implementations ---

    def _momentum_features(self, close: np.ndarray) -> dict[str, float]:
        """Log returns at various lookback periods."""
        n = len(close)
        current = close[-1]
        features: dict[str, float] = {}

        # Map feature name to approximate bar count (assuming daily bars)
        lookbacks = {
            "ret_1h": 1, "ret_4h": 1, "ret_1d": 1, "ret_3d": 3,
            "ret_7d": 7, "ret_14d": 14, "ret_30d": 30, "ret_90d": 90,
        }

        for name, bars in lookbacks.items():
            if n > bars and close[-1 - bars] > 0:
                features[name] = math.log(current / close[-1 - bars])
            else:
                features[name] = float("nan")

        return features

    def _volatility_features(
        self, close: np.ndarray, high: np.ndarray, low: np.ndarray,
    ) -> dict[str, float]:
        """Realized vol and Parkinson estimator."""
        features: dict[str, float] = {}
        log_returns = np.diff(np.log(close))

        for name, window in [("vol_1d", 1), ("vol_7d", 7), ("vol_30d", 30), ("vol_90d", 90)]:
            if len(log_returns) >= window:
                features[name] = float(np.std(log_returns[-window:]))
            else:
                features[name] = float("nan")

        # Vol-of-vol: std of rolling 7-day vol
        if len(log_returns) >= 30:
            rolling_vols = [
                np.std(log_returns[i : i + 7])
                for i in range(len(log_returns) - 30, len(log_returns) - 7 + 1)
            ]
            features["vol_of_vol"] = float(np.std(rolling_vols)) if rolling_vols else float("nan")
        else:
            features["vol_of_vol"] = float("nan")

        # Parkinson volatility (uses high/low range)
        if len(high) >= 7:
            hl_ratio = np.log(high[-7:] / np.maximum(low[-7:], 1e-10))
            features["parkinson_vol"] = float(
                np.sqrt(np.mean(hl_ratio**2) / (4 * math.log(2)))
            )
        else:
            features["parkinson_vol"] = float("nan")

        return features

    def _volume_features(self, volume: np.ndarray) -> dict[str, float]:
        """Volume ratios and trends."""
        features: dict[str, float] = {}
        n = len(volume)

        # Volume ratio: recent / average
        if n >= 1:
            avg_7 = np.mean(volume[-7:]) if n >= 7 else np.mean(volume)
            avg_30 = np.mean(volume[-30:]) if n >= 30 else np.mean(volume)
            current_vol = volume[-1]

            features["vol_ratio_1d"] = (
                float(current_vol / avg_7) if avg_7 > 0 else float("nan")
            )
            features["vol_ratio_7d"] = (
                float(avg_7 / avg_30) if avg_30 > 0 else float("nan")
            )

            # Volume trend: slope of last 7 days
            if n >= 7:
                x = np.arange(7, dtype=float)
                y = volume[-7:]
                if np.std(y) > 0:
                    features["vol_trend"] = float(np.corrcoef(x, y)[0, 1])
                else:
                    features["vol_trend"] = 0.0
            else:
                features["vol_trend"] = float("nan")

            # Relative volume (current vs 90d avg)
            avg_90 = np.mean(volume[-90:]) if n >= 90 else np.mean(volume)
            features["relative_volume"] = (
                float(current_vol / avg_90) if avg_90 > 0 else float("nan")
            )
        else:
            features.update({
                "vol_ratio_1d": float("nan"),
                "vol_ratio_7d": float("nan"),
                "vol_trend": float("nan"),
                "relative_volume": float("nan"),
            })

        return features

    def _contract_features(
        self, current_price: float, metadata: ContractMetadata, as_of: datetime,
    ) -> dict[str, float]:
        """Contract-specific features: moneyness, TTE, distance to strike."""
        strike = metadata.extra.get("strike", 0)
        year = metadata.extra.get("expiry_year", 2026)
        month = metadata.extra.get("expiry_month", 6)
        day = metadata.extra.get("expiry_day", 15)

        try:
            expiry = datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
        except ValueError:
            return {
                "moneyness": float("nan"),
                "tte_days": float("nan"),
                "norm_distance": float("nan"),
                "iv_rv_gap": float("nan"),
            }

        tte_seconds = max(0, (expiry - as_of).total_seconds())
        tte_days = tte_seconds / 86400.0

        if strike > 0 and current_price > 0:
            moneyness = math.log(current_price / strike)
            norm_distance = moneyness / max(0.01, math.sqrt(tte_days / 365.25))
        else:
            moneyness = float("nan")
            norm_distance = float("nan")

        return {
            "moneyness": moneyness,
            "tte_days": tte_days,
            "norm_distance": norm_distance,
            "iv_rv_gap": 0.0,  # Placeholder — needs implied vol from market
        }

    def _regime_features(self, close: np.ndarray) -> dict[str, float]:
        """RSI, trend strength, drawdown from ATH."""
        features: dict[str, float] = {}
        n = len(close)

        # RSI(14)
        if n >= 15:
            deltas = np.diff(close[-15:])
            gains = np.maximum(deltas, 0)
            losses = np.maximum(-deltas, 0)
            avg_gain = np.mean(gains)
            avg_loss = np.mean(losses)
            if avg_loss > 0:
                rs = avg_gain / avg_loss
                features["rsi_14"] = float(100.0 - 100.0 / (1.0 + rs))
            else:
                features["rsi_14"] = 100.0
        else:
            features["rsi_14"] = float("nan")

        # Trend strength: R² of linear regression on last 30 bars
        if n >= 30:
            x = np.arange(30, dtype=float)
            y = close[-30:]
            corr = np.corrcoef(x, y)[0, 1]
            features["trend_strength"] = float(corr**2)
        else:
            features["trend_strength"] = float("nan")

        # Drawdown from all-time high
        if n >= 1:
            ath = float(np.max(close))
            features["drawdown_from_ath"] = (float(close[-1]) - ath) / ath if ath > 0 else 0.0
        else:
            features["drawdown_from_ath"] = float("nan")

        return features

    def _calendar_features(self, as_of: datetime) -> dict[str, float]:
        """Cyclical calendar features encoded as sin transforms."""
        hour = as_of.hour
        dow = as_of.weekday()
        month = as_of.month

        return {
            "hour_sin": math.sin(2 * math.pi * hour / 24),
            "dow_sin": math.sin(2 * math.pi * dow / 7),
            "month_sin": math.sin(2 * math.pi * (month - 1) / 12),
        }
