"""Equities feature extractor for prediction model.

Extracts ~145 features from price data, fundamentals, LLM analysis,
insider signals, macro indicators, alternative data, options flow,
and analyst price targets for equity prediction.

Feature groups:
    - Technical (35): SMA ratios, RSI, MACD, Bollinger, ATR, returns,
      volatility, volume, OBV, stochastics, Williams %R
    - Cross-Sectional Alpha (14): momentum (1w/1m/3m/6m/12m), reversal,
      idiosyncratic vol, Amihud illiquidity, turnover, max return,
      dollar volume, 52w-high ratio, buyback/shareholder yield
    - Fundamental (25): valuation, profitability, growth, leverage,
      earnings surprise
    - LLM-derived (15): Claude analyst scores (management, moat, risk,
      catalysts, conviction)
    - Insider (7): net buys, cluster, officer/director, recency
    - Macro/Sector (22): VIX, yield curve, credit spread, DXY, FOMC,
      sector relative strength, cross-domain regime, real rate,
      breakeven, fed funds, HY spread, ICSA
    - Alternative (11): news sentiment, institutional, short interest,
      analyst estimates, congressional trading
    - Options Flow (4): put/call ratio, IV percentile, unusual volume,
      volume ratio
    - Congressional (3): net buys, buyer count, bipartisan flag
    - Price Target (2): analyst target upside, analyst count
    - Financial Scores (4): Altman Z, Piotroski F, interest coverage
    - FMP Technical (3): ADX, CCI, sector perf relative

Total: 145 features
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

NAN = float("nan")


class EquitiesFeatureExtractor:
    """Extract features from price, fundamental, LLM, insider, and macro data."""

    # ------------------------------------------------------------------ #
    #  Public API                                                         #
    # ------------------------------------------------------------------ #

    def extract(
        self,
        prices: pd.DataFrame | None = None,
        fundamentals: dict | None = None,
        llm_analysis: object | None = None,
        insider_signals: dict | None = None,
        macro: dict[str, pd.DataFrame] | None = None,
        as_of: datetime | None = None,
        sector_etf_prices: pd.DataFrame | None = None,
        spy_prices: pd.DataFrame | None = None,
        # Alternative data sources (Tier 2 + 3)
        news_signals: dict | None = None,
        institutional_signals: dict | None = None,
        short_interest_signals: dict | None = None,
        estimates_data: dict | None = None,
        options_flow: dict | None = None,
        congressional_signals: dict | None = None,
        price_target_data: dict | None = None,
        cross_domain_signals: dict | None = None,
        financial_scores: dict | None = None,
        fmp_technical: dict | None = None,
    ) -> dict[str, float]:
        """Extract all features at a point in time.

        Each data source is optional; missing sources produce NaN features
        (XGBoost handles NaN natively).

        Args:
            prices: OHLCV DataFrame (date, open, high, low, close, volume,
                    adj_close).  Must be sorted ascending by date.
            fundamentals: Dict from ingestion store (snake_case keys).
            llm_analysis: EquityAnalysis dataclass from Claude analyst.
            insider_signals: Dict from InsiderFetcher.compute_insider_signals.
            macro: Dict of FRED series_id -> DataFrame(timestamp, value).
            as_of: Point in time for calendar/recency features.
            sector_etf_prices: Sector ETF OHLCV DataFrame (for relative
                               strength).
            spy_prices: SPY OHLCV DataFrame (for relative strength).
            news_signals: Dict from EquityNewsFetcher.compute_news_signals.
            institutional_signals: Dict from InstitutionalFetcher.compute_institutional_signals.
            short_interest_signals: Dict from ShortInterestFetcher.compute_short_signals.
            estimates_data: Dict with eps_revision_pct key.
            options_flow: Dict from OptionsFlowFetcher.compute_options_signals.
            congressional_signals: Dict from CongressionalFetcher.compute_congressional_signals.
            price_target_data: Dict with avg_target, analyst_count keys.

        Returns:
            Dict of feature_name -> value.
        """
        features = self._empty_features()

        features.update(self._technical_features(prices, as_of))
        features.update(self._cross_sectional_alpha_features(
            prices, fundamentals, spy_prices,
        ))
        features.update(self._fundamental_features(fundamentals))
        features.update(self._llm_features(llm_analysis, as_of))
        features.update(self._insider_features(insider_signals))
        features.update(
            self._macro_features(
                macro, as_of, sector_etf_prices, spy_prices,
                cross_domain_signals,
            )
        )
        features.update(self._alternative_features(
            news_signals, institutional_signals, short_interest_signals,
            estimates_data, congressional_signals,
        ))
        features.update(self._options_features(options_flow))
        features.update(self._price_target_features(price_target_data, prices))
        features.update(self._financial_score_features(financial_scores))
        features.update(self._fmp_technical_features(fmp_technical))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of all feature names."""
        return list(self._empty_features().keys())

    # ------------------------------------------------------------------ #
    #  Feature catalog (NaN defaults)                                     #
    # ------------------------------------------------------------------ #

    def _empty_features(self) -> dict[str, float]:
        """Return dict of all features initialised to NaN."""
        names = [
            # --- Technical (35) ---
            "sma_20_ratio", "sma_50_ratio", "sma_200_ratio",
            "sma_20_50_cross", "sma_50_200_cross",
            "rsi_14", "rsi_7",
            "macd_signal", "macd_histogram",
            "bb_pct_b", "bb_width",
            "atr_14", "atr_ratio",
            "volume_zscore_20", "volume_ratio",
            "ret_1d", "ret_5d", "ret_21d", "ret_63d", "ret_126d", "ret_252d",
            "vol_21d", "vol_63d", "vol_ratio",
            "high_52w_pct", "drawdown_from_high",
            "adv_20",
            "price_gap", "intraday_range",
            "up_days_ratio_20", "consecutive_up",
            "obv_slope_20",
            "williams_r_14",
            "stochastic_k", "stochastic_d",
            # --- Cross-Sectional Alpha (14) ---
            # Momentum at multiple horizons (Gu, Kelly & Xiu 2020)
            "ret_1w", "ret_1m", "ret_3m", "ret_6m", "ret_12m",
            "ret_1m_rev",  # Short-term reversal (1-week return)
            # Idiosyncratic volatility (residual after SPY beta removal)
            "idio_vol_1m",
            # Amihud (2002) illiquidity: |return| / dollar_volume
            "illiquidity_amihud",
            # Turnover: volume / shares outstanding proxy
            "turnover_1m",
            # Maximum daily return in past month (lottery demand proxy)
            "max_ret_1m",
            # Average daily dollar volume
            "dollar_volume_1m",
            # Price / 52-week high (George & Hwang 2004)
            "high_52w_ratio",
            # Shareholder yield (Mebane Faber): buyback + dividend
            "buyback_yield",
            "total_shareholder_yield",
            # --- Fundamental (25) ---
            "pe_ratio", "pe_forward", "pb_ratio", "ps_ratio", "ev_ebitda",
            "roe", "roa", "roic",
            "gross_margin", "operating_margin", "net_margin",
            "revenue_growth_yoy", "revenue_growth_qoq", "earnings_growth_yoy",
            "debt_to_equity", "current_ratio",
            "fcf_yield", "dividend_yield", "payout_ratio",
            "revenue_per_share", "book_value_per_share",
            "earnings_surprise_avg", "earnings_surprise_streak",
            "revenue_beat_rate", "margin_expansion",
            # --- LLM-derived (15) ---
            "llm_management_quality", "llm_moat_durability",
            "llm_revenue_quality", "llm_growth_trajectory",
            "llm_risk_severity", "llm_accounting_red_flags",
            "llm_forward_guidance_confidence",
            "llm_competitive_position_delta",
            "llm_catalyst_present", "llm_catalyst_type_encoded",
            "llm_sector_tailwind", "llm_valuation_attractiveness",
            "llm_overall_conviction",
            "llm_used_llm", "llm_analysis_age_days",
            # --- Insider (7) ---
            "insider_net_buys_90d", "insider_buy_ratio",
            "insider_officer_buys", "insider_director_buys",
            "insider_cluster_buy",
            "insider_total_value", "insider_recency_days",
            # --- Macro/Sector (22) ---
            "macro_vix", "macro_vix_zscore",
            "macro_yield_curve",
            "macro_dxy_ret_21d",
            "macro_credit_spread",
            "macro_days_to_fomc", "macro_is_fomc_week",
            "sector_relative_strength_21d",
            # Cross-domain (economics regime → equities)
            "macro_hawkish_prob",
            "macro_regime_shift_1m",
            "macro_cpi_surprise_z",
            "macro_nfp_surprise_z",
            "macro_gdp_surprise_z",
            "macro_fed_sentiment",
            # FRED macro expansion
            "macro_real_rate",
            "macro_breakeven_10y",
            "macro_breakeven_change",
            "macro_fed_funds",
            "macro_rate_momentum",
            "macro_hy_spread",
            "macro_icsa_4wk_avg",
            "macro_icsa_change",
            # --- News/Sentiment (3) ---
            "news_sentiment_avg_30d",
            "news_volume_zscore_30d",
            "news_sentiment_momentum",
            # --- Institutional (4) ---
            "institutional_holders_change",
            "institutional_shares_change",
            "institutional_concentration",
            "institutional_ownership_pct",
            # --- Short Interest (3) ---
            "short_pct_float",
            "short_change_30d",
            "days_to_cover",
            # --- Analyst Estimates (1) ---
            "eps_revision_pct",
            # --- Options Flow (4) ---
            "options_put_call_ratio",
            "options_iv_percentile",
            "options_unusual_volume",
            "options_volume_ratio",
            # --- Congressional (3) ---
            "congress_net_buys_90d",
            "congress_buyer_count",
            "congress_bipartisan_flag",
            # --- Price Target (2) ---
            "analyst_target_upside",
            "analyst_count",
            # --- Financial Scores (4) ---
            "altman_z_score",
            "piotroski_f_score",
            "interest_coverage",
            "financial_health_composite",
            # --- FMP Technical (3) ---
            "adx_14d",
            "cci_20d",
            "sector_perf_relative",
        ]
        return {n: NAN for n in names}

    # ================================================================== #
    #  Category 1: Technical Features (35)                                #
    # ================================================================== #

    def _technical_features(
        self,
        prices: pd.DataFrame | None,
        as_of: datetime | None,
    ) -> dict[str, float]:
        """Compute technical indicators from OHLCV data."""
        keys = [
            "sma_20_ratio", "sma_50_ratio", "sma_200_ratio",
            "sma_20_50_cross", "sma_50_200_cross",
            "rsi_14", "rsi_7",
            "macd_signal", "macd_histogram",
            "bb_pct_b", "bb_width",
            "atr_14", "atr_ratio",
            "volume_zscore_20", "volume_ratio",
            "ret_1d", "ret_5d", "ret_21d", "ret_63d", "ret_126d", "ret_252d",
            "vol_21d", "vol_63d", "vol_ratio",
            "high_52w_pct", "drawdown_from_high",
            "adv_20",
            "price_gap", "intraday_range",
            "up_days_ratio_20", "consecutive_up",
            "obv_slope_20",
            "williams_r_14",
            "stochastic_k", "stochastic_d",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if prices is None or prices.empty:
            return out

        try:
            df = prices.copy()

            # Ensure we have required columns
            for col in ("close", "high", "low", "volume"):
                if col not in df.columns:
                    return out

            close = df["close"].values.astype(float)
            high = df["high"].values.astype(float)
            low = df["low"].values.astype(float)
            volume = df["volume"].values.astype(float)
            open_ = df["open"].values.astype(float) if "open" in df.columns else close

            n = len(close)
            if n < 2:
                return out

            c = close[-1]

            # --- SMA ratios ---
            sma20 = self._sma(close, 20)
            sma50 = self._sma(close, 50)
            sma200 = self._sma(close, 200)

            if sma20 is not None and sma20 != 0:
                out["sma_20_ratio"] = c / sma20
            if sma50 is not None and sma50 != 0:
                out["sma_50_ratio"] = c / sma50
            if sma200 is not None and sma200 != 0:
                out["sma_200_ratio"] = c / sma200
            if sma20 is not None and sma50 is not None and sma50 != 0:
                out["sma_20_50_cross"] = sma20 / sma50 - 1.0
            if sma50 is not None and sma200 is not None and sma200 != 0:
                out["sma_50_200_cross"] = sma50 / sma200 - 1.0

            # --- RSI ---
            rsi14 = self._rsi(close, 14)
            if rsi14 is not None:
                out["rsi_14"] = rsi14
            rsi7 = self._rsi(close, 7)
            if rsi7 is not None:
                out["rsi_7"] = rsi7

            # --- MACD ---
            macd_line, signal_line = self._macd(close)
            if macd_line is not None and signal_line is not None:
                out["macd_signal"] = macd_line - signal_line
                out["macd_histogram"] = macd_line - signal_line

            # --- Bollinger Bands ---
            bb = self._bollinger(close, 20, 2.0)
            if bb is not None:
                upper, middle, lower = bb
                band_width = upper - lower
                if band_width > 0:
                    out["bb_pct_b"] = (c - lower) / band_width
                if middle != 0:
                    out["bb_width"] = band_width / middle

            # --- ATR ---
            atr14 = self._atr(high, low, close, 14)
            atr30 = self._atr(high, low, close, 30)
            if atr14 is not None and c != 0:
                out["atr_14"] = atr14 / c
            if atr14 is not None and atr30 is not None and atr30 != 0:
                out["atr_ratio"] = atr14 / atr30

            # --- Volume ---
            if n >= 20:
                vol_window = volume[-20:]
                vol_mean = np.nanmean(vol_window)
                vol_std = np.nanstd(vol_window, ddof=1)
                if vol_std > 0:
                    out["volume_zscore_20"] = (volume[-1] - vol_mean) / vol_std
                if vol_mean > 0:
                    out["volume_ratio"] = volume[-1] / vol_mean

            # --- Returns ---
            for label, lag in [
                ("ret_1d", 1), ("ret_5d", 5), ("ret_21d", 21),
                ("ret_63d", 63), ("ret_126d", 126), ("ret_252d", 252),
            ]:
                if n > lag and close[-1 - lag] != 0:
                    out[label] = (c - close[-1 - lag]) / close[-1 - lag]

            # --- Realised volatility ---
            if n > 21:
                log_rets = np.diff(np.log(close[-22:]))
                out["vol_21d"] = float(np.std(log_rets, ddof=1) * np.sqrt(252))
            if n > 63:
                log_rets_63 = np.diff(np.log(close[-64:]))
                out["vol_63d"] = float(np.std(log_rets_63, ddof=1) * np.sqrt(252))
            if not np.isnan(out["vol_21d"]) and not np.isnan(out["vol_63d"]):
                if out["vol_63d"] != 0:
                    out["vol_ratio"] = out["vol_21d"] / out["vol_63d"]

            # --- 52-week high/low ---
            if n >= 252:
                high_52w = np.nanmax(high[-252:])
                low_52w = np.nanmin(low[-252:])
                rng = high_52w - low_52w
                if rng > 0:
                    out["high_52w_pct"] = (c - low_52w) / rng
                if high_52w != 0:
                    out["drawdown_from_high"] = (c - high_52w) / high_52w

            # --- Average dollar volume ---
            if n >= 20:
                dv = close[-20:] * volume[-20:]
                out["adv_20"] = float(np.nanmean(dv))

            # --- Price gap (open vs previous close) ---
            if n >= 2 and close[-2] != 0:
                out["price_gap"] = (open_[-1] - close[-2]) / close[-2]

            # --- Intraday range ---
            if open_[-1] != 0:
                out["intraday_range"] = (high[-1] - low[-1]) / open_[-1]

            # --- Up days ratio (20d) ---
            if n > 20:
                daily_rets = np.diff(close[-21:])
                out["up_days_ratio_20"] = float(np.mean(daily_rets > 0))

            # --- Consecutive up/down days ---
            if n > 1:
                out["consecutive_up"] = float(self._consecutive_direction(close))

            # --- OBV slope (20d) ---
            if n >= 20:
                obv_slope = self._obv_slope(close, volume, 20)
                if obv_slope is not None:
                    out["obv_slope_20"] = obv_slope

            # --- Williams %R ---
            wr = self._williams_r(high, low, close, 14)
            if wr is not None:
                out["williams_r_14"] = wr

            # --- Stochastic oscillator ---
            stoch = self._stochastic(high, low, close, 14, 3)
            if stoch is not None:
                out["stochastic_k"] = stoch[0]
                out["stochastic_d"] = stoch[1]

        except Exception:
            logger.warning("Technical feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 1b: Cross-Sectional Alpha Features (14)                   #
    # ================================================================== #

    def _cross_sectional_alpha_features(
        self,
        prices: pd.DataFrame | None,
        fundamentals: dict | None,
        spy_prices: pd.DataFrame | None = None,
    ) -> dict[str, float]:
        """Compute cross-sectional alpha features from Gu, Kelly & Xiu (2020).

        These features are the dominant predictors in cross-sectional return
        prediction: momentum, liquidity, volatility, and shareholder yield.
        """
        keys = [
            "ret_1w", "ret_1m", "ret_3m", "ret_6m", "ret_12m",
            "ret_1m_rev", "idio_vol_1m", "illiquidity_amihud",
            "turnover_1m", "max_ret_1m", "dollar_volume_1m",
            "high_52w_ratio", "buyback_yield", "total_shareholder_yield",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if prices is None or prices.empty:
            return out

        try:
            close = prices["close"].values.astype(float)
            volume = prices["volume"].values.astype(float)
            n = len(close)

            if n < 2:
                return out

            c = close[-1]

            # --- Momentum at multiple horizons ---
            for label, lag in [
                ("ret_1w", 5), ("ret_1m", 21), ("ret_3m", 63),
                ("ret_6m", 126), ("ret_12m", 252),
            ]:
                if n > lag and close[-1 - lag] != 0:
                    out[label] = (c - close[-1 - lag]) / close[-1 - lag]

            # --- Short-term reversal (1-week return for reversal signal) ---
            # This is the 5-day return used as a reversal (negative momentum) signal
            if n > 5 and close[-6] != 0:
                out["ret_1m_rev"] = (c - close[-6]) / close[-6]

            # --- Idiosyncratic volatility (1-month) ---
            # Residual vol after removing market (SPY) beta
            if n > 21:
                stock_rets = np.diff(np.log(close[-22:]))
                if spy_prices is not None and len(spy_prices) >= 22:
                    spy_close = spy_prices["close"].values.astype(float)
                    if len(spy_close) >= 22:
                        market_rets = np.diff(np.log(spy_close[-22:]))
                        if len(market_rets) == len(stock_rets):
                            # OLS beta: cov(stock, mkt) / var(mkt)
                            cov = np.cov(stock_rets, market_rets)
                            mkt_var = cov[1, 1]
                            if mkt_var > 0:
                                beta = cov[0, 1] / mkt_var
                                residuals = stock_rets - beta * market_rets
                                out["idio_vol_1m"] = float(
                                    np.std(residuals, ddof=1) * np.sqrt(252)
                                )
                if np.isnan(out["idio_vol_1m"]):
                    # Fallback: total vol if no SPY data
                    out["idio_vol_1m"] = float(
                        np.std(stock_rets, ddof=1) * np.sqrt(252)
                    )

            # --- Amihud (2002) illiquidity ratio ---
            # Average of |daily return| / dollar volume over past 21 days
            if n > 21:
                daily_rets = np.abs(np.diff(close[-22:]) / close[-22:-1])
                dollar_vol = close[-21:] * volume[-21:]
                # Avoid division by zero
                valid = dollar_vol > 0
                if valid.any():
                    illiq_vals = daily_rets[valid] / dollar_vol[valid]
                    out["illiquidity_amihud"] = float(np.mean(illiq_vals)) * 1e6

            # --- Turnover (1-month average) ---
            # Volume / shares outstanding proxy (use average dollar volume as proxy)
            if n >= 21:
                avg_vol = np.nanmean(volume[-21:])
                # Normalize by average volume to get relative turnover
                total_avg = np.nanmean(volume) if np.nanmean(volume) > 0 else 1.0
                out["turnover_1m"] = float(avg_vol / total_avg)

            # --- Maximum daily return in past month (lottery demand) ---
            if n > 21:
                daily_rets_raw = np.diff(close[-22:]) / close[-22:-1]
                out["max_ret_1m"] = float(np.nanmax(daily_rets_raw))

            # --- Average daily dollar volume (1-month) ---
            if n >= 21:
                dv = close[-21:] * volume[-21:]
                out["dollar_volume_1m"] = float(np.nanmean(dv))

            # --- Price / 52-week high ratio (George & Hwang 2004) ---
            if n >= 252:
                high_vals = (
                    prices["high"].values.astype(float)
                    if "high" in prices.columns
                    else close
                )
                high_52w = np.nanmax(high_vals[-252:])
                if high_52w > 0:
                    out["high_52w_ratio"] = c / high_52w

            # --- Shareholder yield features ---
            if fundamentals is not None:
                div_yield = fundamentals.get("dividend_yield")
                if div_yield is not None:
                    try:
                        div_y = float(div_yield)
                    except (ValueError, TypeError):
                        div_y = 0.0
                else:
                    div_y = 0.0

                # Buyback yield from share repurchase data
                buyback = fundamentals.get("buyback_yield")
                if buyback is not None:
                    try:
                        out["buyback_yield"] = float(buyback)
                    except (ValueError, TypeError):
                        pass

                # Total shareholder yield = dividend + buyback
                bb_y = out["buyback_yield"] if not np.isnan(out["buyback_yield"]) else 0.0
                out["total_shareholder_yield"] = div_y + bb_y

        except Exception:
            logger.warning("Cross-sectional alpha feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 2: Fundamental Features (25)                              #
    # ================================================================== #

    def _fundamental_features(
        self, fundamentals: dict | None
    ) -> dict[str, float]:
        """Extract fundamental ratios from FMP data."""
        keys = [
            "pe_ratio", "pe_forward", "pb_ratio", "ps_ratio", "ev_ebitda",
            "roe", "roa", "roic",
            "gross_margin", "operating_margin", "net_margin",
            "revenue_growth_yoy", "revenue_growth_qoq", "earnings_growth_yoy",
            "debt_to_equity", "current_ratio",
            "fcf_yield", "dividend_yield", "payout_ratio",
            "revenue_per_share", "book_value_per_share",
            "earnings_surprise_avg", "earnings_surprise_streak",
            "revenue_beat_rate", "margin_expansion",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if fundamentals is None:
            return out
        if isinstance(fundamentals, pd.DataFrame):
            if fundamentals.empty:
                return out
            fundamentals = fundamentals.sort_values("date").iloc[-1].to_dict()

        try:
            # Simple 1:1 mappings using ingestion store snake_case keys.
            # The trainer converts the fundamentals DataFrame to a dict
            # with these column names before passing to extract().
            _map = {
                "pe_ratio": "pe",
                "pe_forward": "forward_pe",
                "pb_ratio": "pb",
                "ps_ratio": "ps",
                "ev_ebitda": "ev_ebitda",
                "roe": "roe",
                "roa": "roa",
                "roic": "roic",
                "gross_margin": "gross_margin",
                "operating_margin": "operating_margin",
                "net_margin": "net_margin",
                "revenue_growth_yoy": "revenue_growth_yoy",
                "revenue_growth_qoq": "revenue_growth_qoq",
                "earnings_growth_yoy": "earnings_growth_yoy",
                "debt_to_equity": "debt_to_equity",
                "current_ratio": "current_ratio",
                "fcf_yield": "fcf_yield",
                "dividend_yield": "dividend_yield",
                "payout_ratio": "payout_ratio",
                "revenue_per_share": "revenue_per_share",
                "book_value_per_share": "book_value_per_share",
            }

            for feat, store_key in _map.items():
                val = fundamentals.get(store_key)
                if val is not None:
                    try:
                        fval = float(val)
                        # PE ratio: NaN if negative earnings (meaningless)
                        if feat == "pe_ratio" and fval < 0:
                            continue
                        out[feat] = fval
                    except (ValueError, TypeError):
                        pass

            # --- Earnings surprise features ---
            # These can come from two paths:
            # 1. Trainer: merged into dict from EarningsFetcher.compute_earnings_signals()
            # 2. Live: earningsSurprises list from FMP profile (legacy)
            for direct_key in (
                "earnings_surprise_avg",
                "earnings_surprise_streak",
                "revenue_beat_rate",
            ):
                val = fundamentals.get(direct_key)
                if val is not None:
                    try:
                        out[direct_key] = float(val)
                    except (ValueError, TypeError):
                        pass

            # Legacy path: earningsSurprises list (from FMP profile)
            if np.isnan(out["earnings_surprise_avg"]):
                surprises = fundamentals.get("earningsSurprises", [])
                if surprises and isinstance(surprises, list):
                    recent = surprises[:4]
                    surprise_vals = []
                    beat_count = 0
                    streak = 0
                    prev_dir = None
                    for s in recent:
                        sv = s.get("actualEarningResult")
                        if sv is not None:
                            try:
                                surprise_vals.append(float(sv))
                            except (ValueError, TypeError):
                                pass
                        rb = s.get("revenueBeat")
                        if rb is True:
                            beat_count += 1

                    if surprise_vals:
                        out["earnings_surprise_avg"] = float(np.mean(surprise_vals))

                    for s in recent:
                        sv = s.get("actualEarningResult")
                        if sv is not None:
                            try:
                                direction = 1 if float(sv) > 0 else -1
                            except (ValueError, TypeError):
                                continue
                            if prev_dir is None:
                                prev_dir = direction
                                streak = direction
                            elif direction == prev_dir:
                                streak += direction
                            else:
                                break
                    out["earnings_surprise_streak"] = float(streak)

                    if recent:
                        out["revenue_beat_rate"] = beat_count / len(recent)

            # Margin expansion: operating margin change QoQ
            margin_change = fundamentals.get("margin_expansion")
            if margin_change is not None:
                try:
                    out["margin_expansion"] = float(margin_change)
                except (ValueError, TypeError):
                    pass

        except Exception:
            logger.warning("Fundamental feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 3: LLM-Derived Features (15)                              #
    # ================================================================== #

    def _llm_features(
        self, llm_analysis: object | None, as_of: datetime | None
    ) -> dict[str, float]:
        """Extract features from Claude EquityAnalysis dataclass."""
        keys = [
            "llm_management_quality", "llm_moat_durability",
            "llm_revenue_quality", "llm_growth_trajectory",
            "llm_risk_severity", "llm_accounting_red_flags",
            "llm_forward_guidance_confidence",
            "llm_competitive_position_delta",
            "llm_catalyst_present", "llm_catalyst_type_encoded",
            "llm_sector_tailwind", "llm_valuation_attractiveness",
            "llm_overall_conviction",
            "llm_used_llm", "llm_analysis_age_days",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if llm_analysis is None:
            return out

        try:
            # Direct float fields (0-1 scale)
            _float_fields = {
                "llm_management_quality": "management_quality",
                "llm_moat_durability": "moat_durability",
                "llm_revenue_quality": "revenue_quality",
                "llm_growth_trajectory": "growth_trajectory",
                "llm_risk_severity": "risk_severity",
                "llm_accounting_red_flags": "accounting_red_flags",
                "llm_forward_guidance_confidence": "forward_guidance_confidence",
                "llm_competitive_position_delta": "competitive_position_delta",
                "llm_sector_tailwind": "sector_tailwind",
                "llm_valuation_attractiveness": "valuation_attractiveness",
                "llm_overall_conviction": "overall_conviction",
            }
            for feat, attr in _float_fields.items():
                val = getattr(llm_analysis, attr, None)
                if val is not None:
                    out[feat] = float(val)

            # Catalyst present (bool -> 0/1)
            cp = getattr(llm_analysis, "catalyst_present", None)
            if cp is not None:
                out["llm_catalyst_present"] = 1.0 if cp else 0.0

            # Catalyst type encoded (ordinal)
            _catalyst_encoding = {
                "product_launch": 0.0,
                "M_and_A": 1.0,
                "restructuring": 2.0,
                "regulatory": 3.0,
                "earnings": 4.0,
                "other": 5.0,
            }
            ct = getattr(llm_analysis, "catalyst_type", None)
            if ct is not None:
                out["llm_catalyst_type_encoded"] = _catalyst_encoding.get(
                    ct, 5.0
                )

            # LLM usage flag
            used = getattr(llm_analysis, "used_llm", None)
            if used is not None:
                out["llm_used_llm"] = 1.0 if used else 0.0

            # Analysis age in days
            analyzed_at = getattr(llm_analysis, "analyzed_at", None)
            if analyzed_at and as_of is not None:
                try:

                    at_dt = datetime.fromisoformat(str(analyzed_at))
                    ref = as_of
                    # Align timezone awareness
                    if at_dt.tzinfo is not None and ref.tzinfo is None:
                        ref = ref.replace(tzinfo=UTC)
                    elif at_dt.tzinfo is None and ref.tzinfo is not None:
                        at_dt = at_dt.replace(tzinfo=UTC)
                    age = (ref - at_dt).total_seconds() / 86400.0
                    out["llm_analysis_age_days"] = max(age, 0.0)
                except (ValueError, TypeError):
                    pass

        except Exception:
            logger.warning("LLM feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 4: Insider Features (7)                                   #
    # ================================================================== #

    def _insider_features(
        self, insider_signals: dict | None
    ) -> dict[str, float]:
        """Extract insider trading signal features."""
        keys = [
            "insider_net_buys_90d", "insider_buy_ratio",
            "insider_officer_buys", "insider_director_buys",
            "insider_cluster_buy",
            "insider_total_value", "insider_recency_days",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not insider_signals:
            return out

        try:
            # Map from InsiderFetcher.compute_insider_signals keys
            nb = insider_signals.get("net_insider_buys_90d")
            if nb is not None:
                out["insider_net_buys_90d"] = float(nb)

            br = insider_signals.get("insider_buy_ratio")
            if br is not None:
                out["insider_buy_ratio"] = float(br)

            ob = insider_signals.get("officer_buy_count")
            if ob is not None:
                out["insider_officer_buys"] = float(ob)

            db = insider_signals.get("director_buy_count")
            if db is not None:
                out["insider_director_buys"] = float(db)

            cb = insider_signals.get("cluster_buy_flag")
            if cb is not None:
                out["insider_cluster_buy"] = 1.0 if cb else 0.0

            # Total buy value (log-transformed for scale)
            tv = insider_signals.get("total_buy_value")
            if tv is not None:
                out["insider_total_value"] = float(np.log(float(tv) + 1.0))

            # Days since last insider buy
            rd = insider_signals.get("recency_days")
            if rd is not None:
                out["insider_recency_days"] = float(rd)

        except Exception:
            logger.warning("Insider feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 5: Macro / Sector Features (8)                            #
    # ================================================================== #

    def _macro_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime | None,
        sector_etf_prices: pd.DataFrame | None,
        spy_prices: pd.DataFrame | None,
        cross_domain_signals: dict | None = None,
    ) -> dict[str, float]:
        """Extract macro environment, sector, and cross-domain features."""
        keys = [
            "macro_vix", "macro_vix_zscore",
            "macro_yield_curve",
            "macro_dxy_ret_21d",
            "macro_credit_spread",
            "macro_days_to_fomc", "macro_is_fomc_week",
            "sector_relative_strength_21d",
            # Cross-domain
            "macro_hawkish_prob",
            "macro_regime_shift_1m",
            "macro_cpi_surprise_z",
            "macro_nfp_surprise_z",
            "macro_gdp_surprise_z",
            "macro_fed_sentiment",
            # FRED macro expansion
            "macro_real_rate",
            "macro_breakeven_10y",
            "macro_breakeven_change",
            "macro_fed_funds",
            "macro_rate_momentum",
            "macro_hy_spread",
            "macro_icsa_4wk_avg",
            "macro_icsa_change",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        # --- VIX ---
        try:
            vix = self._latest_value(macro, "VIXCLS", as_of)
            if vix is not None:
                out["macro_vix"] = vix

                # VIX Z-score over 252 trading days
                vix_hist = self._series_array(macro, "VIXCLS", as_of, 252)
                if vix_hist is not None and len(vix_hist) >= 60:
                    mu = np.nanmean(vix_hist)
                    sigma = np.nanstd(vix_hist, ddof=1)
                    if sigma > 0:
                        out["macro_vix_zscore"] = (vix - mu) / sigma
        except Exception:
            logger.debug("VIX feature extraction failed", exc_info=True)

        # --- Yield curve (10Y - 2Y) ---
        try:
            y10 = self._latest_value(macro, "DGS10", as_of)
            y2 = self._latest_value(macro, "DGS2", as_of)
            if y10 is not None and y2 is not None:
                out["macro_yield_curve"] = y10 - y2
        except Exception:
            logger.debug("Yield curve feature extraction failed", exc_info=True)

        # --- DXY 21-day return ---
        try:
            dxy_arr = self._series_array(macro, "DTWEXBGS", as_of, 22)
            if dxy_arr is not None and len(dxy_arr) >= 22 and dxy_arr[-22] != 0:
                out["macro_dxy_ret_21d"] = (
                    (dxy_arr[-1] - dxy_arr[-22]) / dxy_arr[-22]
                )
        except Exception:
            logger.debug("DXY feature extraction failed", exc_info=True)

        # --- Credit spread (BAA - AAA) ---
        try:
            baa = self._latest_value(macro, "DBAA", as_of)
            aaa = self._latest_value(macro, "DAAA", as_of)
            if baa is not None and aaa is not None:
                out["macro_credit_spread"] = baa - aaa
        except Exception:
            logger.debug("Credit spread feature extraction failed", exc_info=True)

        # --- FOMC calendar ---
        try:
            if as_of is not None:
                from sibyl.domains.shared.calendar import (
                    days_until_next_fomc,
                    is_fomc_week,
                )

                out["macro_days_to_fomc"] = float(days_until_next_fomc(as_of))
                out["macro_is_fomc_week"] = 1.0 if is_fomc_week(as_of) else 0.0
        except Exception:
            logger.debug("FOMC feature extraction failed", exc_info=True)

        # --- Sector relative strength (21d) ---
        try:
            if (
                sector_etf_prices is not None
                and spy_prices is not None
                and not sector_etf_prices.empty
                and not spy_prices.empty
            ):
                sec_close = sector_etf_prices["close"].values.astype(float)
                spy_close = spy_prices["close"].values.astype(float)

                if len(sec_close) > 21 and len(spy_close) > 21:
                    sec_ret = (sec_close[-1] - sec_close[-22]) / sec_close[-22]
                    spy_ret = (spy_close[-1] - spy_close[-22]) / spy_close[-22]
                    out["sector_relative_strength_21d"] = sec_ret - spy_ret
        except Exception:
            logger.debug(
                "Sector relative strength extraction failed", exc_info=True
            )

        # --- Cross-domain signals (economics regime → equities) ---
        xd = cross_domain_signals or {}
        try:
            regime = xd.get("regime", {})
            if regime:
                hp = regime.get("hawkish_prob")
                if hp is not None:
                    out["macro_hawkish_prob"] = float(hp)

                # Regime shift approximation: we only have current prob,
                # so use observation_count as a proxy for stability
                obs = regime.get("observation_count", 0)
                if hp is not None and obs > 0:
                    # Shift from neutral (0.5) scaled by observations
                    out["macro_regime_shift_1m"] = float(hp) - 0.5

            consensus = xd.get("consensus", {})
            for src_key, feat_key in [
                ("cpi_surprise_z", "macro_cpi_surprise_z"),
                ("nfp_surprise_z", "macro_nfp_surprise_z"),
                ("gdp_surprise_z", "macro_gdp_surprise_z"),
            ]:
                val = consensus.get(src_key)
                if val is not None:
                    out[feat_key] = float(val)

            fed_sent = xd.get("fed_sentiment")
            if fed_sent is not None:
                out["macro_fed_sentiment"] = float(fed_sent)
        except Exception:
            logger.debug("Cross-domain feature extraction failed", exc_info=True)

        # --- Real rate (10Y - breakeven) ---
        try:
            y10 = self._latest_value(macro, "DGS10", as_of)
            bie = self._latest_value(macro, "T10YIE", as_of)
            if y10 is not None and bie is not None:
                out["macro_real_rate"] = y10 - bie
            if bie is not None:
                out["macro_breakeven_10y"] = bie
                bie_chg = self._change_value(macro, "T10YIE", as_of, 21)
                if bie_chg is not None:
                    out["macro_breakeven_change"] = bie_chg
        except Exception:
            logger.debug("Breakeven feature extraction failed", exc_info=True)

        # --- Fed funds ---
        try:
            ff = self._latest_value(macro, "DFF", as_of)
            if ff is not None:
                out["macro_fed_funds"] = ff
            ff_chg = self._change_value(macro, "DFF", as_of, 63)
            if ff_chg is not None:
                out["macro_rate_momentum"] = ff_chg
        except Exception:
            logger.debug("Fed funds feature extraction failed", exc_info=True)

        # --- HY spread (BAMLH0A0HYM2 directly, not BAA-AAA) ---
        try:
            hy = self._latest_value(macro, "BAMLH0A0HYM2", as_of)
            if hy is not None:
                out["macro_hy_spread"] = hy
        except Exception:
            logger.debug("HY spread feature extraction failed", exc_info=True)

        # --- Initial jobless claims ---
        try:
            icsa_avg = self._rolling_mean(macro, "ICSA", as_of, 4)
            if icsa_avg is not None:
                out["macro_icsa_4wk_avg"] = icsa_avg
            icsa_chg = self._change_value(macro, "ICSA", as_of, 4)
            if icsa_chg is not None:
                out["macro_icsa_change"] = icsa_chg
        except Exception:
            logger.debug("ICSA feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 6: Alternative Data Features (11)                          #
    # ================================================================== #

    def _alternative_features(
        self,
        news_signals: dict | None,
        institutional_signals: dict | None,
        short_interest_signals: dict | None,
        estimates_data: dict | None,
        congressional_signals: dict | None,
    ) -> dict[str, float]:
        """Extract alternative data features."""
        keys = [
            "news_sentiment_avg_30d", "news_volume_zscore_30d",
            "news_sentiment_momentum",
            "institutional_holders_change", "institutional_shares_change",
            "institutional_concentration", "institutional_ownership_pct",
            "short_pct_float", "short_change_30d", "days_to_cover",
            "eps_revision_pct",
            "congress_net_buys_90d", "congress_buyer_count",
            "congress_bipartisan_flag",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        # News signals
        if news_signals:
            for k in ("news_sentiment_avg_30d", "news_volume_zscore_30d",
                       "news_sentiment_momentum"):
                val = news_signals.get(k)
                if val is not None:
                    out[k] = float(val)

        # Institutional signals
        if institutional_signals:
            _inst_map = {
                "institutional_holders_change": "institutional_holders_change",
                "institutional_shares_change": "institutional_shares_change",
                "institutional_concentration": "institutional_concentration",
                "institutional_ownership_pct": "institutional_ownership_pct",
            }
            for feat, sig_key in _inst_map.items():
                val = institutional_signals.get(sig_key)
                if val is not None:
                    out[feat] = float(val)

        # Short interest signals
        if short_interest_signals:
            _short_map = {
                "short_pct_float": "short_pct_float",
                "short_change_30d": "short_change_30d",
                "days_to_cover": "days_to_cover",
            }
            for feat, sig_key in _short_map.items():
                val = short_interest_signals.get(sig_key)
                if val is not None:
                    out[feat] = float(val)

        # EPS revision
        if estimates_data:
            val = estimates_data.get("eps_revision_pct")
            if val is not None:
                out["eps_revision_pct"] = float(val)

        # Congressional signals
        if congressional_signals:
            _cong_map = {
                "congress_net_buys_90d": "congress_net_buys_90d",
                "congress_buyer_count": "congress_buyer_count",
                "congress_bipartisan_flag": "congress_bipartisan_flag",
            }
            for feat, sig_key in _cong_map.items():
                val = congressional_signals.get(sig_key)
                if val is not None:
                    out[feat] = float(val)

        return out

    # ================================================================== #
    #  Category 7: Options Flow Features (4)                               #
    # ================================================================== #

    def _options_features(
        self, options_flow: dict | None,
    ) -> dict[str, float]:
        """Extract options flow features."""
        keys = [
            "options_put_call_ratio", "options_iv_percentile",
            "options_unusual_volume", "options_volume_ratio",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not options_flow:
            return out

        _map = {
            "options_put_call_ratio": "options_put_call_ratio",
            "options_iv_percentile": "options_iv_percentile",
            "options_unusual_volume": "options_unusual_volume",
            "options_volume_ratio": "options_volume_ratio",
        }
        for feat, sig_key in _map.items():
            val = options_flow.get(sig_key)
            if val is not None:
                out[feat] = float(val)

        return out

    # ================================================================== #
    #  Category 8: Price Target Features (2)                               #
    # ================================================================== #

    def _price_target_features(
        self,
        price_target_data: dict | None,
        prices: pd.DataFrame | None = None,
    ) -> dict[str, float]:
        """Extract analyst price target features."""
        keys = ["analyst_target_upside", "analyst_count"]
        out: dict[str, float] = {k: NAN for k in keys}

        if not price_target_data:
            return out

        try:
            count = price_target_data.get("analyst_count")
            if count is not None:
                out["analyst_count"] = float(count)

            avg_target = price_target_data.get("avg_target")
            if avg_target is not None and prices is not None and not prices.empty:
                current_price = float(prices.sort_values("date")["close"].iloc[-1])
                if current_price > 0:
                    out["analyst_target_upside"] = (
                        float(avg_target) - current_price
                    ) / current_price
        except Exception:
            logger.warning("Price target feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 9: Financial Score Features (4)                            #
    # ================================================================== #

    def _financial_score_features(
        self,
        financial_scores: dict | None,
    ) -> dict[str, float]:
        """Extract financial health score features (Altman Z, Piotroski F)."""
        keys = [
            "altman_z_score", "piotroski_f_score",
            "interest_coverage", "financial_health_composite",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not financial_scores:
            return out

        try:
            az = financial_scores.get("altman_z")
            if az is not None:
                out["altman_z_score"] = float(az)

            pf = financial_scores.get("piotroski_f")
            if pf is not None:
                out["piotroski_f_score"] = float(pf)

            ic = financial_scores.get("interest_coverage")
            if ic is not None:
                out["interest_coverage"] = float(ic)

            # Composite: normalized average of all three
            # Altman Z: >2.99 = safe, <1.81 = distress → normalize to 0-1
            # Piotroski F: 0-9 → normalize to 0-1
            # Interest coverage: >3 = healthy → clip and normalize
            components: list[float] = []
            if az is not None:
                components.append(max(0.0, min(1.0, (float(az) - 1.0) / 3.0)))
            if pf is not None:
                components.append(float(pf) / 9.0)
            if ic is not None:
                components.append(max(0.0, min(1.0, float(ic) / 10.0)))

            if components:
                out["financial_health_composite"] = sum(components) / len(components)
        except Exception:
            logger.warning("Financial score feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 10: FMP Technical Features (3)                             #
    # ================================================================== #

    def _fmp_technical_features(
        self,
        fmp_technical: dict | None,
    ) -> dict[str, float]:
        """Extract FMP-sourced technical indicators (ADX, CCI, sector perf)."""
        keys = ["adx_14d", "cci_20d", "sector_perf_relative"]
        out: dict[str, float] = {k: NAN for k in keys}

        if not fmp_technical:
            return out

        try:
            adx = fmp_technical.get("adx_14d")
            if adx is not None:
                out["adx_14d"] = float(adx)

            cci = fmp_technical.get("cci_20d")
            if cci is not None:
                out["cci_20d"] = float(cci)

            sector_rel = fmp_technical.get("sector_perf_relative")
            if sector_rel is not None:
                out["sector_perf_relative"] = float(sector_rel)
        except Exception:
            logger.warning("FMP technical feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Technical indicator helpers (no external TA library)                #
    # ================================================================== #

    @staticmethod
    def _sma(arr: np.ndarray, period: int) -> float | None:
        """Simple moving average of the last *period* values."""
        if len(arr) < period:
            return None
        return float(np.nanmean(arr[-period:]))

    @staticmethod
    def _ema(arr: np.ndarray, period: int) -> np.ndarray | None:
        """Exponential moving average (full array).

        Uses the standard multiplier ``2 / (period + 1)`` and initialises
        with the SMA of the first *period* values.
        """
        if len(arr) < period:
            return None
        alpha = 2.0 / (period + 1)
        ema = np.empty_like(arr, dtype=float)
        ema[:period] = NAN
        ema[period - 1] = np.nanmean(arr[:period])
        for i in range(period, len(arr)):
            ema[i] = alpha * arr[i] + (1 - alpha) * ema[i - 1]
        return ema

    @staticmethod
    def _rsi(close: np.ndarray, period: int) -> float | None:
        """Relative Strength Index (Wilder's smoothing)."""
        if len(close) < period + 1:
            return None
        deltas = np.diff(close)
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)

        # Seed with SMA
        avg_gain = np.mean(gains[:period])
        avg_loss = np.mean(losses[:period])

        # Wilder's smoothing for remaining
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period

        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return float(100.0 - 100.0 / (1.0 + rs))

    def _macd(
        self, close: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9
    ) -> tuple[float | None, float | None]:
        """MACD line and signal line (latest values)."""
        ema_fast = self._ema(close, fast)
        ema_slow = self._ema(close, slow)
        if ema_fast is None or ema_slow is None:
            return None, None

        macd_line = ema_fast - ema_slow
        # Signal line is EMA of MACD line
        # Find first valid index (where both EMAs exist)
        valid_start = slow - 1  # EMA slow starts here
        if len(macd_line) - valid_start < signal:
            return float(macd_line[-1]), None

        macd_valid = macd_line[valid_start:]
        signal_ema = self._ema(macd_valid, signal)
        if signal_ema is None:
            return float(macd_line[-1]), None

        return float(macd_line[-1]), float(signal_ema[-1])

    @staticmethod
    def _bollinger(
        close: np.ndarray, period: int, num_std: float
    ) -> tuple[float, float, float] | None:
        """Bollinger Bands: (upper, middle, lower)."""
        if len(close) < period:
            return None
        window = close[-period:]
        middle = float(np.nanmean(window))
        std = float(np.nanstd(window, ddof=1))
        return (middle + num_std * std, middle, middle - num_std * std)

    @staticmethod
    def _atr(
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        period: int,
    ) -> float | None:
        """Average True Range (Wilder's smoothing)."""
        n = len(close)
        if n < period + 1:
            return None

        # True range
        tr = np.empty(n - 1)
        for i in range(1, n):
            tr[i - 1] = max(
                high[i] - low[i],
                abs(high[i] - close[i - 1]),
                abs(low[i] - close[i - 1]),
            )

        if len(tr) < period:
            return None

        # Wilder's smoothing
        atr = np.mean(tr[:period])
        for i in range(period, len(tr)):
            atr = (atr * (period - 1) + tr[i]) / period

        return float(atr)

    @staticmethod
    def _consecutive_direction(close: np.ndarray) -> int:
        """Count consecutive up or down days at the end of the series.

        Positive for up-streak, negative for down-streak.
        """
        if len(close) < 2:
            return 0
        count = 0
        for i in range(len(close) - 1, 0, -1):
            diff = close[i] - close[i - 1]
            if diff > 0:
                if count >= 0:
                    count += 1
                else:
                    break
            elif diff < 0:
                if count <= 0:
                    count -= 1
                else:
                    break
            else:
                break
        return count

    @staticmethod
    def _obv_slope(
        close: np.ndarray, volume: np.ndarray, period: int
    ) -> float | None:
        """On-Balance Volume slope over *period* days (normalised)."""
        n = len(close)
        if n < period + 1:
            return None

        # Compute OBV for the window
        obv = np.zeros(period + 1)
        start = n - period - 1
        for i in range(1, period + 1):
            idx = start + i
            if close[idx] > close[idx - 1]:
                obv[i] = obv[i - 1] + volume[idx]
            elif close[idx] < close[idx - 1]:
                obv[i] = obv[i - 1] - volume[idx]
            else:
                obv[i] = obv[i - 1]

        # Linear regression slope (normalised by mean volume)
        x = np.arange(len(obv), dtype=float)
        obv_range = np.nanmax(np.abs(obv))
        if obv_range == 0:
            return 0.0

        # Normalise OBV to [-1, 1] range for comparable slope
        obv_norm = obv / obv_range
        # Slope via least-squares: slope = cov(x, y) / var(x)
        x_mean = np.mean(x)
        y_mean = np.mean(obv_norm)
        cov_xy = np.mean((x - x_mean) * (obv_norm - y_mean))
        var_x = np.var(x)
        if var_x == 0:
            return 0.0
        return float(cov_xy / var_x)

    @staticmethod
    def _williams_r(
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        period: int,
    ) -> float | None:
        """Williams %R: -100 to 0."""
        if len(close) < period:
            return None
        highest = np.nanmax(high[-period:])
        lowest = np.nanmin(low[-period:])
        rng = highest - lowest
        if rng == 0:
            return -50.0  # Neutral when flat
        return float(-100.0 * (highest - close[-1]) / rng)

    @staticmethod
    def _stochastic(
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        k_period: int,
        d_period: int,
    ) -> tuple[float, float] | None:
        """Stochastic oscillator (%K, %D).  0-100."""
        n = len(close)
        if n < k_period + d_period - 1:
            return None

        # Compute raw %K for the last d_period values
        k_values = []
        for i in range(d_period):
            idx = n - d_period + i
            start = idx - k_period + 1
            if start < 0:
                return None
            highest = np.nanmax(high[start : idx + 1])
            lowest = np.nanmin(low[start : idx + 1])
            rng = highest - lowest
            if rng == 0:
                k_values.append(50.0)
            else:
                k_values.append(100.0 * (close[idx] - lowest) / rng)

        pct_k = k_values[-1]
        pct_d = float(np.mean(k_values))
        return (pct_k, pct_d)

    # ================================================================== #
    #  FRED / macro helpers (delegates to shared MacroDataProvider)       #
    # ================================================================== #

    @staticmethod
    def _latest_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime | None,
    ) -> float | None:
        """Get the latest value for a FRED series at or before as_of."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        return MacroDataProvider.latest_value(macro, series_id, as_of)

    @staticmethod
    def _series_array(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime | None,
        lookback: int,
    ) -> np.ndarray | None:
        """Get the last *lookback* values for a FRED series up to as_of."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        return MacroDataProvider.series_array(macro, series_id, as_of, lookback)

    @staticmethod
    def _change_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime | None,
        lookback: int,
    ) -> float | None:
        """Get the change in a FRED series over *lookback* observations."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        return MacroDataProvider.change_value(macro, series_id, as_of, lookback)

    @staticmethod
    def _rolling_mean(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime | None,
        window: int,
    ) -> float | None:
        """Compute rolling mean over the last *window* observations."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        return MacroDataProvider.rolling_mean(macro, series_id, as_of, window)
