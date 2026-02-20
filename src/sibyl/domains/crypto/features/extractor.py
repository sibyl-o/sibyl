"""Crypto feature extractor for ML model training.

Computes ~56 features from OHLCV + supplementary data for a given point in time.

Feature groups:
    - Momentum (8): returns at 1h, 4h, 1d, 3d, 7d, 14d, 30d, 90d
    - Volatility (6): realized vol at multiple timeframes, vol-of-vol, Parkinson
    - Volume (4): volume ratios, trend, relative volume
    - Contract-specific (4): moneyness, TTE, normalized distance, iv-rv gap
    - Regime (3): RSI, trend strength, drawdown from ATH
    - Calendar (3): hour-of-day, day-of-week, month
    - Microstructure (3): IBS, return skewness, SMA cross (151 Strategies)
    - Derivatives (4): funding rate, 7d avg funding, OI change 1d/7d
    - Implied vol (1): live Deribit IV
    - Macro (5): VIX, VIX change, DXY, 10Y yield, yield curve
    - VRP (3): regime, z-score, momentum of volatility risk premium
    - Event calendar (4): days to FOMC/CPI, FOMC week flag, post-FOMC hours
    - Cross-asset (2): BTC/ETH spread and its z-score
    - Support/Resistance (2): pivot distance, Donchian position
    - Contrarian (2): contrarian signal, smart money indicator
    - Fear & Greed (2): index level (normalized), 7-day change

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
        *,
        funding_rates: pd.DataFrame | None = None,
        open_interest: pd.DataFrame | None = None,
        implied_vol: float | None = None,
        macro: dict[str, pd.DataFrame] | None = None,
        cross_asset_prices: pd.DataFrame | None = None,
        fear_greed: pd.DataFrame | None = None,
    ) -> dict[str, float]:
        """Extract features at a point in time.

        Args:
            prices: OHLCV DataFrame with columns: timestamp, open, high, low, close, volume.
                    Must be sorted by timestamp ascending.
            metadata: Parsed contract metadata (strike, expiry, etc.).
            as_of: Point in time for feature extraction.
            funding_rates: Optional DataFrame with columns: timestamp, rate.
            open_interest: Optional DataFrame with columns: timestamp, oi.
            implied_vol: Optional current implied volatility (annualized).
            macro: Optional dict of series_id → DataFrame with columns: timestamp, value.
            cross_asset_prices: Optional OHLCV DataFrame for the paired asset (BTC↔ETH).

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
        vol_features = self._volatility_features(close, high, low)
        features.update(vol_features)

        # --- Volume features (4) ---
        features.update(self._volume_features(volume))

        # --- Contract-specific features (4) ---
        features.update(
            self._contract_features(current_price, metadata, as_of, implied_vol, vol_features),
        )

        # --- Regime features (3) ---
        features.update(self._regime_features(close))

        # --- Calendar features (3) ---
        features.update(self._calendar_features(as_of))

        # --- Microstructure features (3) ---
        features.update(self._microstructure_features(close, high, low))

        # --- Derivatives features (4) ---
        features.update(self._derivatives_features(funding_rates, open_interest, as_of))

        # --- Implied vol feature (1) ---
        features["implied_vol"] = implied_vol if implied_vol is not None else float("nan")

        # --- Macro features (5) ---
        features.update(self._macro_features(macro, as_of))

        # --- VRP features (3) ---
        features.update(self._vrp_features(implied_vol, vol_features, close))

        # --- Event calendar features (4) ---
        features.update(self._event_calendar_features(as_of))

        # --- Cross-asset features (2) ---
        features.update(self._cross_asset_features(close, cross_asset_prices, as_of))

        # --- Support/Resistance features (2) ---
        features.update(self._sr_features(close, high, low, current_price, metadata))

        # --- Contrarian features (2) ---
        features.update(self._contrarian_features(close, volume, open_interest, as_of))

        # --- Fear & Greed features (2) ---
        features.update(self._fear_greed_features(fear_greed, as_of))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of all feature names."""
        return list(self._empty_features().keys())

    def core_feature_names(self) -> list[str]:
        """Return feature names derived from OHLCV data only.

        These are the features that should be non-NaN when sufficient
        price history is available.  Supplementary features (derivatives,
        IV, macro, VRP, event calendar, cross-asset, contrarian) are
        expected to be NaN when their data sources are not provided —
        XGBoost handles NaN natively.
        """
        supplementary = {
            "funding_rate", "funding_rate_7d_avg",
            "oi_change_1d", "oi_change_7d",
            "implied_vol", "iv_rv_gap",
            "vix", "vix_change_7d", "dxy", "yield_10y", "yield_curve",
            # VRP requires implied vol
            "vrp_regime", "vrp_zscore", "vrp_momentum",
            # Cross-asset requires the other asset's data
            "btc_eth_spread", "btc_eth_spread_zscore",
            # Contrarian uses OI data
            "contrarian_signal", "smart_money_indicator",
            # Fear & Greed requires external API data
            "fear_greed_index", "fear_greed_change_7d",
        }
        return [n for n in self.feature_names() if n not in supplementary]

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
            # Microstructure (151 Trading Strategies)
            "ibs", "return_skewness", "sma_cross",
            # Derivatives
            "funding_rate", "funding_rate_7d_avg",
            "oi_change_1d", "oi_change_7d",
            # Implied vol
            "implied_vol",
            # Macro
            "vix", "vix_change_7d", "dxy", "yield_10y", "yield_curve",
            # VRP (volatility risk premium)
            "vrp_regime", "vrp_zscore", "vrp_momentum",
            # Event calendar
            "days_to_fomc", "is_fomc_week", "days_to_cpi", "post_fomc_hours",
            # Cross-asset
            "btc_eth_spread", "btc_eth_spread_zscore",
            # Support/Resistance
            "pivot_distance", "donchian_position",
            # Contrarian
            "contrarian_signal", "smart_money_indicator",
            # Fear & Greed
            "fear_greed_index", "fear_greed_change_7d",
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
        self,
        current_price: float,
        metadata: ContractMetadata,
        as_of: datetime,
        implied_vol: float | None = None,
        vol_features: dict[str, float] | None = None,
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

        # iv_rv_gap: implied vol - 30d realized vol
        iv_rv_gap: float = float("nan")
        if implied_vol is not None and vol_features is not None:
            rv_30d = vol_features.get("vol_30d")
            if rv_30d is not None and not math.isnan(rv_30d):
                iv_rv_gap = implied_vol - rv_30d

        return {
            "moneyness": moneyness,
            "tte_days": tte_days,
            "norm_distance": norm_distance,
            "iv_rv_gap": iv_rv_gap,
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

    def _derivatives_features(
        self,
        funding_rates: pd.DataFrame | None,
        open_interest: pd.DataFrame | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Funding rate and open interest features."""
        features: dict[str, float] = {
            "funding_rate": float("nan"),
            "funding_rate_7d_avg": float("nan"),
            "oi_change_1d": float("nan"),
            "oi_change_7d": float("nan"),
        }

        if funding_rates is not None and not funding_rates.empty:
            as_of_ts = _ensure_ts(as_of, funding_rates["timestamp"])
            fr = funding_rates[funding_rates["timestamp"] <= as_of_ts]
            if not fr.empty:
                features["funding_rate"] = float(fr["rate"].iloc[-1])
                if len(fr) >= 21:  # ~7d at 8h intervals (3/day)
                    features["funding_rate_7d_avg"] = float(fr["rate"].iloc[-21:].mean())
                elif len(fr) >= 3:
                    features["funding_rate_7d_avg"] = float(fr["rate"].mean())

        if open_interest is not None and not open_interest.empty:
            as_of_ts = _ensure_ts(as_of, open_interest["timestamp"])
            oi = open_interest[open_interest["timestamp"] <= as_of_ts]
            if len(oi) >= 2:
                latest = float(oi["oi"].iloc[-1])
                if latest > 0:
                    prev_1d = float(oi["oi"].iloc[-2])
                    features["oi_change_1d"] = (latest - prev_1d) / prev_1d if prev_1d > 0 else 0.0
                if len(oi) >= 8:
                    prev_7d = float(oi["oi"].iloc[-8])
                    features["oi_change_7d"] = (latest - prev_7d) / prev_7d if prev_7d > 0 else 0.0

        return features

    def _macro_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Macro indicator features from FRED data."""
        features: dict[str, float] = {
            "vix": float("nan"),
            "vix_change_7d": float("nan"),
            "dxy": float("nan"),
            "yield_10y": float("nan"),
            "yield_curve": float("nan"),
        }

        if macro is None:
            return features

        def _latest(series_id: str) -> float | None:
            df = macro.get(series_id)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if filtered.empty:
                return None
            return float(filtered["value"].iloc[-1])

        def _change(series_id: str, lookback: int) -> float | None:
            df = macro.get(series_id)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) < lookback + 1:
                return None
            current = float(filtered["value"].iloc[-1])
            past = float(filtered["value"].iloc[-lookback - 1])
            return current - past

        vix = _latest("VIXCLS")
        if vix is not None:
            features["vix"] = vix
        vix_change = _change("VIXCLS", 5)  # ~5 business days ≈ 7 calendar days
        if vix_change is not None:
            features["vix_change_7d"] = vix_change

        dxy = _latest("DTWEXBGS")
        if dxy is not None:
            features["dxy"] = dxy

        yield_10y = _latest("DGS10")
        if yield_10y is not None:
            features["yield_10y"] = yield_10y

        yield_2y = _latest("DGS2")
        if yield_10y is not None and yield_2y is not None:
            features["yield_curve"] = yield_10y - yield_2y

        return features

    def _microstructure_features(
        self, close: np.ndarray, high: np.ndarray, low: np.ndarray,
    ) -> dict[str, float]:
        """Microstructure features from 151 Trading Strategies.

        - ibs: Internal Bar Strength (Ch. 4.4) — (close-low)/(high-low).
          IBS < 0.2 is a proven mean-reversion signal (next bar likely up).
        - return_skewness: Rolling 20-bar skewness of returns (Ch. 9.5).
          Captures asymmetric tail risk beyond what volatility measures.
        - sma_cross: Binary SMA(50) vs SMA(200) indicator (Ch. 3.12).
          1 if short MA > long MA (uptrend), 0 otherwise.
        """
        features: dict[str, float] = {
            "ibs": float("nan"),
            "return_skewness": float("nan"),
            "sma_cross": float("nan"),
        }
        n = len(close)

        # IBS: (close - low) / (high - low) for the latest bar
        if n >= 1:
            bar_range = float(high[-1] - low[-1])
            if bar_range > 0:
                features["ibs"] = float((close[-1] - low[-1]) / bar_range)
            else:
                features["ibs"] = 0.5  # No range → neutral

        # Return skewness: rolling 20-bar skewness
        if n >= 21:
            log_returns = np.diff(np.log(close[-21:]))  # 20 returns from 21 prices
            mean_r = np.mean(log_returns)
            std_r = np.std(log_returns)
            if std_r > 1e-10:
                features["return_skewness"] = float(
                    np.mean(((log_returns - mean_r) / std_r) ** 3)
                )

        # SMA cross: SMA(50) vs SMA(200) — binary trend regime
        if n >= 200:
            sma_50 = float(np.mean(close[-50:]))
            sma_200 = float(np.mean(close[-200:]))
            features["sma_cross"] = 1.0 if sma_50 > sma_200 else 0.0
        elif n >= 50:
            # Fallback: compare SMA(50) to full-history SMA if < 200 bars
            sma_50 = float(np.mean(close[-50:]))
            sma_all = float(np.mean(close))
            features["sma_cross"] = 1.0 if sma_50 > sma_all else 0.0

        return features

    # --- New feature groups (151 Trading Strategies) ---

    def _vrp_features(
        self,
        implied_vol: float | None,
        vol_features: dict[str, float],
        close: np.ndarray,
    ) -> dict[str, float]:
        """Volatility risk premium features (Ch. 7.4).

        The VRP (IV - RV) is a well-documented risk premium.
        - vrp_regime: categorical encoding (high=2, normal=1, low=0)
        - vrp_zscore: z-score of current VRP vs trailing 30d distribution
        - vrp_momentum: 5d change in VRP (acceleration of fear/complacency)
        """
        features: dict[str, float] = {
            "vrp_regime": float("nan"),
            "vrp_zscore": float("nan"),
            "vrp_momentum": float("nan"),
        }

        rv_30d = vol_features.get("vol_30d")
        if implied_vol is None or rv_30d is None or math.isnan(rv_30d) or rv_30d <= 0:
            return features

        # VRP ratio: IV / RV
        vrp_ratio = implied_vol / rv_30d

        # Regime encoding: high (fearful, IV >> RV), normal, low (complacent)
        if vrp_ratio > 1.3:
            features["vrp_regime"] = 2.0  # high VRP — market fearful
        elif vrp_ratio < 0.8:
            features["vrp_regime"] = 0.0  # low VRP — market complacent
        else:
            features["vrp_regime"] = 1.0  # normal

        # Z-score requires trailing VRP distribution from rolling realized vol
        log_returns = np.diff(np.log(close))
        if len(log_returns) >= 35:
            # Compute rolling 30d realized vol for the last 30 windows
            trailing_rvs = []
            for i in range(max(0, len(log_returns) - 60), len(log_returns) - 29):
                trailing_rvs.append(float(np.std(log_returns[i : i + 30])))

            if len(trailing_rvs) >= 5:
                # VRP series: use current IV against each trailing RV
                vrp_series = np.array([implied_vol / rv if rv > 0 else 0 for rv in trailing_rvs])
                vrp_mean = float(np.mean(vrp_series))
                vrp_std = float(np.std(vrp_series))
                if vrp_std > 1e-10:
                    features["vrp_zscore"] = (vrp_ratio - vrp_mean) / vrp_std

        # VRP momentum: compare current VRP ratio to 5d-ago VRP ratio
        if len(log_returns) >= 35:
            rv_5d_ago = float(np.std(log_returns[-(30 + 5) : -5])) if len(log_returns) >= 35 else 0
            if rv_5d_ago > 0:
                vrp_5d_ago = implied_vol / rv_5d_ago
                features["vrp_momentum"] = vrp_ratio - vrp_5d_ago

        return features

    def _event_calendar_features(self, as_of: datetime) -> dict[str, float]:
        """FOMC/CPI event calendar features (Ch. 19.5).

        Binary contracts expiring near macro events have fundamentally
        different pricing dynamics due to elevated uncertainty.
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

    def _cross_asset_features(
        self,
        close: np.ndarray,
        cross_asset_prices: pd.DataFrame | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """BTC/ETH relative spread features (Ch. 3.8 Pairs Trading).

        When BTC and ETH diverge, the laggard tends to catch up.
        """
        features: dict[str, float] = {
            "btc_eth_spread": float("nan"),
            "btc_eth_spread_zscore": float("nan"),
        }

        if cross_asset_prices is None or cross_asset_prices.empty:
            return features

        as_of_ts = _ensure_ts(as_of, cross_asset_prices["timestamp"])
        ca = cross_asset_prices[cross_asset_prices["timestamp"] <= as_of_ts]

        if len(ca) < 2 or len(close) < 2:
            return features

        ca_close = ca["close"].values

        # 1-day log return for each asset
        if len(close) >= 2 and len(ca_close) >= 2:
            ret_self = math.log(close[-1] / close[-2]) if close[-2] > 0 else 0.0
            ret_cross = math.log(ca_close[-1] / ca_close[-2]) if ca_close[-2] > 0 else 0.0
            features["btc_eth_spread"] = ret_self - ret_cross

        # Z-score of spread over last 30 days
        lookback = min(30, len(close) - 1, len(ca_close) - 1)
        if lookback >= 7:
            spreads = []
            for i in range(1, lookback + 1):
                idx = -i
                idx_prev = -(i + 1)
                if abs(idx_prev) <= len(close) and abs(idx_prev) <= len(ca_close):
                    r_self = math.log(close[idx] / close[idx_prev]) if close[idx_prev] > 0 else 0.0
                    r_cross = (
                        math.log(ca_close[idx] / ca_close[idx_prev])
                        if ca_close[idx_prev] > 0 else 0.0
                    )
                    spreads.append(r_self - r_cross)

            if len(spreads) >= 7:
                spread_arr = np.array(spreads)
                s_mean = float(np.mean(spread_arr))
                s_std = float(np.std(spread_arr))
                if s_std > 1e-10:
                    features["btc_eth_spread_zscore"] = (
                        features["btc_eth_spread"] - s_mean
                    ) / s_std

        return features

    def _sr_features(
        self,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        current_price: float,
        metadata: ContractMetadata,
    ) -> dict[str, float]:
        """Support/Resistance features (Ch. 3.14, 3.15).

        Pivot points and Donchian channels identify price levels where
        reversals are likely — critical for strike-relative pricing.
        """
        features: dict[str, float] = {
            "pivot_distance": float("nan"),
            "donchian_position": float("nan"),
        }

        n = len(close)
        if n < 2:
            return features

        # Pivot point: (yesterday's H + L + C) / 3, normalized by ATR
        prev_h = float(high[-2])
        prev_l = float(low[-2])
        prev_c = float(close[-2])
        pivot = (prev_h + prev_l + prev_c) / 3.0

        # ATR(14) for normalization
        if n >= 15:
            tr_values = []
            for i in range(-14, 0):
                tr = max(
                    high[i] - low[i],
                    abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]),
                )
                tr_values.append(tr)
            atr = float(np.mean(tr_values))
            if atr > 0:
                features["pivot_distance"] = (current_price - pivot) / atr

        # Donchian position: where current price sits in N-day range [0, 1]
        donchian_n = min(20, n)
        if donchian_n >= 2:
            n_high = float(np.max(high[-donchian_n:]))
            n_low = float(np.min(low[-donchian_n:]))
            channel_width = n_high - n_low
            if channel_width > 0:
                features["donchian_position"] = (current_price - n_low) / channel_width

        return features

    def _contrarian_features(
        self,
        close: np.ndarray,
        volume: np.ndarray,
        open_interest: pd.DataFrame | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Contrarian activity filter features (Ch. 10.3.1).

        Mean-reversion filtered by volume spikes and OI growth.
        """
        features: dict[str, float] = {
            "contrarian_signal": float("nan"),
            "smart_money_indicator": float("nan"),
        }

        n = len(close)
        if n < 8:
            return features

        # Mean-reversion score: negative of 7d return (positive = oversold)
        if close[-8] > 0:
            ret_7d = math.log(close[-1] / close[-8])
            mean_rev_score = -ret_7d
        else:
            return features

        # Volume spike: current volume / 30d average volume - 1 (0 = average)
        avg_vol_30 = float(np.mean(volume[-30:])) if n >= 30 else float(np.mean(volume))
        vol_spike = (float(volume[-1]) / avg_vol_30 - 1.0) if avg_vol_30 > 0 else 0.0

        # OI growth (from derivatives data)
        oi_growth = 0.0
        if open_interest is not None and not open_interest.empty:
            as_of_ts = _ensure_ts(as_of, open_interest["timestamp"])
            oi = open_interest[open_interest["timestamp"] <= as_of_ts]
            if len(oi) >= 2:
                latest_oi = float(oi["oi"].iloc[-1])
                prev_oi = float(oi["oi"].iloc[-2])
                if prev_oi > 0:
                    oi_growth = (latest_oi - prev_oi) / prev_oi

        # Contrarian signal: mean_reversion * max(0, volume_spike) * max(0, oi_growth)
        # Only fires when there's a volume overreaction AND new money entering
        features["contrarian_signal"] = (
            mean_rev_score * max(0.0, vol_spike) * max(0.0, oi_growth)
        )

        # Smart money indicator:
        # OI up + price down = accumulation (positive = bullish)
        # OI down + price up = distribution (negative = bearish)
        if open_interest is not None and not open_interest.empty:
            as_of_ts = _ensure_ts(as_of, open_interest["timestamp"])
            oi = open_interest[open_interest["timestamp"] <= as_of_ts]
            if len(oi) >= 2:
                price_change = close[-1] - close[-2] if n >= 2 else 0.0
                oi_change = float(oi["oi"].iloc[-1]) - float(oi["oi"].iloc[-2])
                # Positive when OI rises and price falls (accumulation)
                # Negative when OI falls and price rises (distribution)
                features["smart_money_indicator"] = -price_change * oi_change / max(
                    abs(close[-2]) * max(abs(float(oi["oi"].iloc[-2])), 1.0), 1e-10,
                )

        return features

    def _fear_greed_features(
        self,
        fear_greed: pd.DataFrame | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Fear & Greed Index features.

        - fear_greed_index: latest value normalized to 0.0-1.0
        - fear_greed_change_7d: raw change over 7 days (-100 to +100)
        """
        features: dict[str, float] = {
            "fear_greed_index": float("nan"),
            "fear_greed_change_7d": float("nan"),
        }

        if fear_greed is None or fear_greed.empty:
            return features

        as_of_ts = _ensure_ts(as_of, fear_greed["timestamp"])
        fg = fear_greed[fear_greed["timestamp"] <= as_of_ts]

        if fg.empty:
            return features

        latest = int(fg["value"].iloc[-1])
        features["fear_greed_index"] = latest / 100.0

        if len(fg) >= 8:
            past = int(fg["value"].iloc[-8])
            features["fear_greed_change_7d"] = float(latest - past)

        return features
