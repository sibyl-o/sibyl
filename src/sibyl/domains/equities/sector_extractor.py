"""Sector ETF feature extractor for rotation model.

Purpose-built extractor for 11 GICS sector ETFs + SPY. Computes ~40
features in 5 groups for cross-sectional sector rotation prediction.

Unlike the individual stock extractor (145 features, many NaN), this
extractor uses only data that is always available: ETF prices and FRED
macro series. No LLM, insider, news, or institutional data needed.

Feature groups:
    - Multi-window momentum (12): trailing returns + cross-sectional ranks
    - Trend/technical (10): SMA, RSI, MACD, Bollinger, ATR, volatility
    - Relative strength (5): ETF vs SPY, ETF vs median, absolute momentum
    - Macro regime (10): VIX, yield curve, credit spread, FOMC, rates
    - Cross-domain (5): econ regime, VIX term structure, credit spread delta,
      FedWatch cut prob, Fed hawkish score

Total: 42 features (all computable from available data)

Usage:
    extractor = SectorETFFeatureExtractor()
    features = extractor.extract(
        etf_prices={"XLK": df_xlk, ...},
        spy_prices=df_spy,
        target_etf="XLK",
        macro=macro_dict,
        as_of=timestamp,
    )
"""

from __future__ import annotations

import logging
from datetime import datetime

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

NAN = float("nan")

# 11 GICS sector ETFs
SECTOR_ETFS = [
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "XLI",
    "XLY",
    "XLP",
    "XLU",
    "XLRE",
    "XLC",
    "XLB",
]


class SectorETFFeatureExtractor:
    """Extract ~40 features for sector ETF rotation prediction.

    All features are computed from ETF close prices and FRED macro data.
    Cross-sectional features (ranks) require all 11 ETF price series.
    """

    @staticmethod
    def feature_names() -> list[str]:
        """Ordered list of all feature names."""
        return [
            # Group A: Multi-window momentum (12)
            "ret_21d",
            "ret_63d",
            "ret_126d",
            "ret_252d",
            "ret_21d_rank",
            "ret_63d_rank",
            "ret_126d_rank",
            "ret_252d_rank",
            "composite_momentum",
            "composite_momentum_rank",
            "momentum_breadth",
            "momentum_acceleration",
            # Group B: Trend/technical (10)
            "sma_50_ratio",
            "sma_200_ratio",
            "sma_50_200_cross",
            "rsi_14",
            "macd_signal",
            "bb_pct_b",
            "atr_ratio",
            "vol_21d",
            "vol_ratio",
            "drawdown_from_high",
            # Group C: Relative strength (5)
            "relative_strength_vs_spy_21d",
            "relative_strength_vs_spy_63d",
            "relative_strength_vs_median_21d",
            "spy_absolute_momentum_252d",
            "spy_absolute_momentum_63d",
            # Group D: Macro regime (10)
            "macro_vix",
            "macro_vix_zscore",
            "macro_yield_curve",
            "macro_fed_funds",
            "macro_rate_momentum",
            "macro_hy_spread",
            "macro_real_rate",
            "macro_breakeven_10y",
            "macro_days_to_fomc",
            "macro_icsa_4wk_avg",
            # Group E: Cross-domain (5)
            "econ_regime_hawkish_prob",
            "vix_term_structure",
            "credit_spread_change_21d",
            "fedwatch_cut_prob",
            "fed_hawkish_score",
        ]

    def extract(
        self,
        *,
        etf_prices: dict[str, pd.DataFrame],
        spy_prices: pd.DataFrame,
        target_etf: str,
        macro: dict[str, pd.DataFrame] | None = None,
        as_of: datetime | pd.Timestamp | None = None,
        cross_domain_signals: dict | None = None,
    ) -> dict[str, float]:
        """Extract features for a single ETF at a point in time.

        Parameters
        ----------
        etf_prices:
            Dict of ETF ticker -> OHLCV DataFrame (date, open, high, low,
            close, volume). Must include all 11 sector ETFs.
        spy_prices:
            SPY OHLCV DataFrame for benchmark comparison.
        target_etf:
            Which ETF to compute features for (e.g. "XLK").
        macro:
            Dict from MacroDataProvider.load() — FRED series.
        as_of:
            Point in time for feature computation (filters data).
        cross_domain_signals:
            Optional dict from CrossDomainSignalProvider.

        Returns
        -------
        Dict of feature_name -> float value.
        """
        features: dict[str, float] = {}

        # Get close price series for target ETF and SPY
        target_close = self._get_close_series(etf_prices.get(target_etf), as_of)
        spy_close = self._get_close_series(spy_prices, as_of)

        # Compute trailing returns for all ETFs (needed for ranking)
        all_returns: dict[str, dict[str, float]] = {}
        for etf in SECTOR_ETFS:
            close = self._get_close_series(etf_prices.get(etf), as_of)
            all_returns[etf] = self._compute_returns(close)

        # Group A: Multi-window momentum
        features.update(
            self._momentum_features(
                target_etf,
                target_close,
                all_returns,
                spy_close,
            )
        )

        # Group B: Trend/technical
        target_df = etf_prices.get(target_etf)
        if target_df is not None and as_of is not None:
            target_df = self._filter_pit(target_df, as_of)
        features.update(self._technical_features(target_close, target_df))

        # Group C: Relative strength
        features.update(
            self._relative_strength_features(
                target_etf,
                all_returns,
                spy_close,
            )
        )

        # Group D: Macro regime
        features.update(self._macro_features(macro, as_of))

        # Group E: Cross-domain signals
        features.update(
            self._cross_domain_features(
                macro,
                as_of,
                cross_domain_signals,
            )
        )

        return features

    # ------------------------------------------------------------------ #
    #  Internal helpers                                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _get_close_series(
        df: pd.DataFrame | None,
        as_of: datetime | pd.Timestamp | None,
    ) -> pd.Series:
        """Extract date-indexed close series, filtered to as_of."""
        if df is None or df.empty:
            return pd.Series(dtype=float)

        df = df.copy()
        df["date"] = pd.to_datetime(df["date"], utc=True)
        df = df.sort_values("date")

        if as_of is not None:
            ts = pd.Timestamp(as_of)
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
            df = df[df["date"] <= ts]

        return df.set_index("date")["close"]

    @staticmethod
    def _filter_pit(
        df: pd.DataFrame,
        as_of: datetime | pd.Timestamp,
    ) -> pd.DataFrame:
        """Filter DataFrame to point-in-time."""
        df = df.copy()
        df["date"] = pd.to_datetime(df["date"], utc=True)
        ts = pd.Timestamp(as_of)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return df[df["date"] <= ts].sort_values("date")

    @staticmethod
    def _compute_returns(close: pd.Series) -> dict[str, float]:
        """Compute trailing returns for standard windows."""
        result: dict[str, float] = {}
        for window, key in [(21, "21d"), (63, "63d"), (126, "126d"), (252, "252d")]:
            if len(close) > window:
                result[key] = float(close.iloc[-1] / close.iloc[-window - 1] - 1.0)
            else:
                result[key] = NAN
        return result

    @staticmethod
    def _rank_across(
        values: dict[str, float],
        target_key: str,
    ) -> float:
        """Compute cross-sectional rank (0-1) for target among all values."""
        valid = {k: v for k, v in values.items() if not np.isnan(v)}
        if not valid or target_key not in valid:
            return NAN
        n = len(valid)
        if n == 1:
            return 0.5
        sorted_keys = sorted(valid, key=lambda k: valid[k])
        rank = sorted_keys.index(target_key)
        return rank / (n - 1)  # 0 = worst, 1 = best

    def _momentum_features(
        self,
        target_etf: str,
        target_close: pd.Series,
        all_returns: dict[str, dict[str, float]],
        spy_close: pd.Series,
    ) -> dict[str, float]:
        """Group A: Multi-window momentum (12 features)."""
        features: dict[str, float] = {}
        target_rets = all_returns.get(target_etf, {})

        # Raw trailing returns
        features["ret_21d"] = target_rets.get("21d", NAN)
        features["ret_63d"] = target_rets.get("63d", NAN)
        features["ret_126d"] = target_rets.get("126d", NAN)
        features["ret_252d"] = target_rets.get("252d", NAN)

        # Cross-sectional ranks
        for window_key in ["21d", "63d", "126d", "252d"]:
            window_vals = {etf: rets.get(window_key, NAN) for etf, rets in all_returns.items()}
            features[f"ret_{window_key}_rank"] = self._rank_across(
                window_vals,
                target_etf,
            )

        # Composite momentum (Asness 2013): 0.5×12m + 0.3×6m + 0.2×3m
        r252 = target_rets.get("252d", NAN)
        r126 = target_rets.get("126d", NAN)
        r63 = target_rets.get("63d", NAN)
        if not any(np.isnan(v) for v in [r252, r126, r63]):
            features["composite_momentum"] = 0.5 * r252 + 0.3 * r126 + 0.2 * r63
        else:
            features["composite_momentum"] = NAN

        # Composite momentum rank
        comp_vals: dict[str, float] = {}
        for etf, rets in all_returns.items():
            r2 = rets.get("252d", NAN)
            r1 = rets.get("126d", NAN)
            r0 = rets.get("63d", NAN)
            if not any(np.isnan(v) for v in [r2, r1, r0]):
                comp_vals[etf] = 0.5 * r2 + 0.3 * r1 + 0.2 * r0
            else:
                comp_vals[etf] = NAN
        features["composite_momentum_rank"] = self._rank_across(
            comp_vals,
            target_etf,
        )

        # Momentum breadth: fraction of windows where ETF > SPY
        spy_rets = self._compute_returns(spy_close)
        n_beat = 0
        n_valid = 0
        for window_key in ["21d", "63d", "126d", "252d"]:
            etf_r = target_rets.get(window_key, NAN)
            spy_r = spy_rets.get(window_key, NAN)
            if not np.isnan(etf_r) and not np.isnan(spy_r):
                n_valid += 1
                if etf_r > spy_r:
                    n_beat += 1
        features["momentum_breadth"] = n_beat / n_valid if n_valid > 0 else NAN

        # Momentum acceleration: ret_63d - ret_126d
        if not np.isnan(r63) and not np.isnan(r126):
            features["momentum_acceleration"] = r63 - r126
        else:
            features["momentum_acceleration"] = NAN

        return features

    def _technical_features(
        self,
        close: pd.Series,
        ohlcv_df: pd.DataFrame | None,
    ) -> dict[str, float]:
        """Group B: Trend/technical (10 features)."""
        features: dict[str, float] = {}
        n = len(close)

        # SMA ratios
        if n >= 50:
            sma50 = float(close.iloc[-50:].mean())
            features["sma_50_ratio"] = float(close.iloc[-1] / sma50) if sma50 > 0 else NAN
        else:
            features["sma_50_ratio"] = NAN

        if n >= 200:
            sma200 = float(close.iloc[-200:].mean())
            features["sma_200_ratio"] = float(close.iloc[-1] / sma200) if sma200 > 0 else NAN
        else:
            features["sma_200_ratio"] = NAN

        # SMA cross: 50/200 golden/death cross
        if n >= 200:
            sma50_now = float(close.iloc[-50:].mean())
            sma200_now = float(close.iloc[-200:].mean())
            features["sma_50_200_cross"] = sma50_now / sma200_now if sma200_now > 0 else NAN
        else:
            features["sma_50_200_cross"] = NAN

        # RSI(14)
        if n >= 15:
            features["rsi_14"] = self._rsi(close, 14)
        else:
            features["rsi_14"] = NAN

        # MACD signal
        if n >= 35:
            features["macd_signal"] = self._macd_signal(close)
        else:
            features["macd_signal"] = NAN

        # Bollinger %B (20-day, 2σ)
        if n >= 20:
            sma20 = close.iloc[-20:].mean()
            std20 = close.iloc[-20:].std()
            if std20 > 0:
                upper = sma20 + 2 * std20
                lower = sma20 - 2 * std20
                features["bb_pct_b"] = float((close.iloc[-1] - lower) / (upper - lower))
            else:
                features["bb_pct_b"] = NAN
        else:
            features["bb_pct_b"] = NAN

        # ATR ratio (14-day ATR / close)
        if ohlcv_df is not None and len(ohlcv_df) >= 15:
            features["atr_ratio"] = self._atr_ratio(ohlcv_df, 14)
        else:
            features["atr_ratio"] = NAN

        # Realized volatility (21-day)
        if n >= 22:
            daily_rets = close.pct_change().dropna().iloc[-21:]
            features["vol_21d"] = float(daily_rets.std() * np.sqrt(252))
        else:
            features["vol_21d"] = NAN

        # Vol ratio: 21d vol / 63d vol (is vol expanding or compressing?)
        if n >= 64:
            vol_21 = close.pct_change().dropna().iloc[-21:].std()
            vol_63 = close.pct_change().dropna().iloc[-63:].std()
            features["vol_ratio"] = float(vol_21 / vol_63) if vol_63 > 0 else NAN
        else:
            features["vol_ratio"] = NAN

        # Drawdown from 52-week high
        if n >= 252:
            high_252 = float(close.iloc[-252:].max())
            features["drawdown_from_high"] = (
                float(close.iloc[-1] / high_252 - 1.0) if high_252 > 0 else NAN
            )
        else:
            features["drawdown_from_high"] = NAN

        return features

    def _relative_strength_features(
        self,
        target_etf: str,
        all_returns: dict[str, dict[str, float]],
        spy_close: pd.Series,
    ) -> dict[str, float]:
        """Group C: Relative strength (5 features)."""
        features: dict[str, float] = {}
        target_rets = all_returns.get(target_etf, {})
        spy_rets = self._compute_returns(spy_close)

        # ETF return minus SPY return (21d and 63d)
        etf_21 = target_rets.get("21d", NAN)
        spy_21 = spy_rets.get("21d", NAN)
        features["relative_strength_vs_spy_21d"] = (
            etf_21 - spy_21 if not np.isnan(etf_21) and not np.isnan(spy_21) else NAN
        )

        etf_63 = target_rets.get("63d", NAN)
        spy_63 = spy_rets.get("63d", NAN)
        features["relative_strength_vs_spy_63d"] = (
            etf_63 - spy_63 if not np.isnan(etf_63) and not np.isnan(spy_63) else NAN
        )

        # ETF vs median sector ETF (21d)
        all_21d = [rets.get("21d", NAN) for rets in all_returns.values()]
        valid_21d = [v for v in all_21d if not np.isnan(v)]
        if valid_21d and not np.isnan(etf_21):
            median_21 = float(np.median(valid_21d))
            features["relative_strength_vs_median_21d"] = etf_21 - median_21
        else:
            features["relative_strength_vs_median_21d"] = NAN

        # SPY absolute momentum (Antonacci gate)
        features["spy_absolute_momentum_252d"] = spy_rets.get("252d", NAN)
        features["spy_absolute_momentum_63d"] = spy_rets.get("63d", NAN)

        return features

    def _macro_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime | pd.Timestamp | None,
    ) -> dict[str, float]:
        """Group D: Macro regime (10 features)."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        features: dict[str, float] = {}

        lv = MacroDataProvider.latest_value
        cv = MacroDataProvider.change_value
        sa = MacroDataProvider.series_array

        # VIX
        vix = lv(macro, "VIXCLS", as_of)
        features["macro_vix"] = vix if vix is not None else NAN

        # VIX z-score (relative to 252-day history)
        vix_arr = sa(macro, "VIXCLS", as_of, 252)
        if vix is not None and vix_arr is not None and len(vix_arr) >= 20:
            mean_v = float(np.nanmean(vix_arr))
            std_v = float(np.nanstd(vix_arr))
            features["macro_vix_zscore"] = (vix - mean_v) / std_v if std_v > 0 else NAN
        else:
            features["macro_vix_zscore"] = NAN

        # Yield curve: 10Y - 2Y
        dgs10 = lv(macro, "DGS10", as_of)
        dgs2 = lv(macro, "DGS2", as_of)
        features["macro_yield_curve"] = (
            dgs10 - dgs2 if dgs10 is not None and dgs2 is not None else NAN
        )

        # Fed funds rate
        ff = lv(macro, "DFF", as_of)
        features["macro_fed_funds"] = ff if ff is not None else NAN

        # Rate momentum: change in DGS10 over 63 observations
        rate_chg = cv(macro, "DGS10", as_of, 63)
        features["macro_rate_momentum"] = rate_chg if rate_chg is not None else NAN

        # HY credit spread
        hy = lv(macro, "BAMLH0A0HYM2", as_of)
        features["macro_hy_spread"] = hy if hy is not None else NAN

        # Real rate: DGS10 - breakeven 10Y
        t10yie = lv(macro, "T10YIE", as_of)
        features["macro_real_rate"] = (
            dgs10 - t10yie if dgs10 is not None and t10yie is not None else NAN
        )

        # Breakeven inflation 10Y
        features["macro_breakeven_10y"] = t10yie if t10yie is not None else NAN

        # Days to next FOMC (approximate from calendar)
        features["macro_days_to_fomc"] = self._days_to_fomc(as_of)

        # ICSA (initial claims) 4-week average
        icsa_arr = sa(macro, "ICSA", as_of, 4)
        if icsa_arr is not None and len(icsa_arr) >= 4:
            features["macro_icsa_4wk_avg"] = float(np.nanmean(icsa_arr))
        else:
            icsa = lv(macro, "ICSA", as_of)
            features["macro_icsa_4wk_avg"] = icsa if icsa is not None else NAN

        return features

    def _cross_domain_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime | pd.Timestamp | None,
        cross_domain_signals: dict | None,
    ) -> dict[str, float]:
        """Group E: Cross-domain signals (5 features)."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        features: dict[str, float] = {}

        # Economics regime hawkish probability
        if cross_domain_signals and "hawkish_prob" in cross_domain_signals:
            features["econ_regime_hawkish_prob"] = float(cross_domain_signals["hawkish_prob"])
        else:
            features["econ_regime_hawkish_prob"] = NAN

        # VIX term structure: current / 63d mean
        lv = MacroDataProvider.latest_value
        sa = MacroDataProvider.series_array
        vix = lv(macro, "VIXCLS", as_of)
        vix_arr = sa(macro, "VIXCLS", as_of, 63)
        if vix is not None and vix_arr is not None and len(vix_arr) >= 20:
            mean_vix = float(np.nanmean(vix_arr))
            features["vix_term_structure"] = vix / mean_vix if mean_vix > 0 else NAN
        else:
            features["vix_term_structure"] = NAN

        # Credit spread change (21 observations)
        hy_chg = MacroDataProvider.change_value(macro, "BAMLH0A0HYM2", as_of, 21)
        features["credit_spread_change_21d"] = hy_chg if hy_chg is not None else NAN

        # FedWatch cut probability — rate-sensitive sectors (XLU, XLRE, XLE, XLF)
        # are directly driven by rate expectations
        if cross_domain_signals and "fedwatch_cut_prob" in cross_domain_signals:
            features["fedwatch_cut_prob"] = float(cross_domain_signals["fedwatch_cut_prob"])
        else:
            features["fedwatch_cut_prob"] = NAN

        # Fed hawkish score from LLM statement analysis
        if cross_domain_signals and "fed_hawkish_score" in cross_domain_signals:
            features["fed_hawkish_score"] = float(cross_domain_signals["fed_hawkish_score"])
        else:
            features["fed_hawkish_score"] = NAN

        return features

    # ------------------------------------------------------------------ #
    #  Technical indicator helpers                                         #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _rsi(close: pd.Series, period: int = 14) -> float:
        """Compute RSI from close prices."""
        delta = close.diff().iloc[-period - 1 :]
        gain = delta.where(delta > 0, 0.0)
        loss = -delta.where(delta < 0, 0.0)
        avg_gain = float(gain.iloc[1:].mean())
        avg_loss = float(loss.iloc[1:].mean())
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return float(100.0 - 100.0 / (1.0 + rs))

    @staticmethod
    def _macd_signal(close: pd.Series) -> float:
        """Compute MACD signal line crossover value."""
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        signal_line = macd_line.ewm(span=9, adjust=False).mean()
        hist = macd_line - signal_line
        # Normalize by close price for comparability across ETFs
        last_close = float(close.iloc[-1])
        return float(hist.iloc[-1] / last_close * 100) if last_close > 0 else NAN

    @staticmethod
    def _atr_ratio(ohlcv: pd.DataFrame, period: int = 14) -> float:
        """Compute ATR / close ratio."""
        if len(ohlcv) < period + 1:
            return NAN

        high = ohlcv["high"].values
        low = ohlcv["low"].values
        close_vals = ohlcv["close"].values

        # True range
        tr = np.maximum(
            high[1:] - low[1:],
            np.maximum(
                np.abs(high[1:] - close_vals[:-1]),
                np.abs(low[1:] - close_vals[:-1]),
            ),
        )

        if len(tr) < period:
            return NAN

        atr = float(np.mean(tr[-period:]))
        last_close = float(close_vals[-1])
        return atr / last_close if last_close > 0 else NAN

    @staticmethod
    def _days_to_fomc(as_of: datetime | pd.Timestamp | None) -> float:
        """Approximate days to next FOMC meeting from FOMC calendar."""
        if as_of is None:
            return NAN

        try:
            from sibyl.domains.shared.fomc_calendar import (
                get_next_fomc_date,
            )

            next_fomc = get_next_fomc_date(as_of)
            if next_fomc is None:
                return NAN
            ts = pd.Timestamp(as_of)
            delta = (pd.Timestamp(next_fomc) - ts).days
            return float(max(0, delta))
        except Exception:
            return NAN
