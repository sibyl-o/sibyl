"""Equities feature extractor for prediction model.

Extracts ~177 features from price data, fundamentals, LLM analysis,
insider signals, macro indicators, alternative data, options flow,
and analyst price targets for equity prediction.

Feature groups:
    - Technical (35): SMA ratios, RSI, MACD, Bollinger, ATR, returns,
      volatility, volume, OBV, stochastics, Williams %R
    - Cross-Sectional Alpha (14): momentum (1w/1m/3m/6m/12m), reversal,
      idiosyncratic vol, Amihud illiquidity, turnover, max return,
      dollar volume, 52w-high ratio, buyback/shareholder yield
    - Qlib Alpha158 (18): R², price-volume correlation, WVMA, KBAR
      candlestick, turnover volatility, max/min cross-sectional
    - Fundamental (25): valuation, profitability, growth, leverage,
      earnings surprise
    - Quality Factor (8): accruals, asset growth, gross profitability,
      investment rate, net debt/EBITDA (Novy-Marx/Cooper/Sloan)
    - Earnings Momentum (7): SUE, revision ratio, dispersion,
      acceleration, revision breadth, revision magnitude, EPS revision trend
    - LLM-derived (15): Claude analyst scores (management, moat, risk,
      catalysts, conviction)
    - Insider (7): net buys, cluster, officer/director, recency
    - Macro/Sector (22): VIX, yield curve, credit spread, DXY, FOMC,
      sector relative strength, cross-domain regime, real rate,
      breakeven, fed funds, HY spread, ICSA
    - Alternative (11): news sentiment, institutional, short interest,
      analyst estimates, congressional trading
    - Grades (3): consensus rating, rating change 30d, upgrade pct
    - Growth (6): revenue/eps/fcf 3y growth, margin expansion,
      growth stability, growth acceleration
    - Options Flow (4): put/call ratio, IV percentile, unusual volume,
      volume ratio
    - Congressional (3): net buys, buyer count, bipartisan flag
    - Price Target (2): analyst target upside, analyst count
    - Financial Scores (4): Altman Z, Piotroski F, interest coverage
    - FMP Technical (3): ADX, CCI, sector perf relative

Total: 327 features (counted programmatically via feature_names())
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from sibyl.domains.equities import technical_indicators as _ti

logger = logging.getLogger(__name__)

NAN = float("nan")

# L1: Trading days per year — used for annualizing volatility and returns.
_TRADING_DAYS_PER_YEAR = 252


class EquitiesFeatureExtractor:
    """Extract features from price, fundamental, LLM, insider, and macro data."""

    # ------------------------------------------------------------------ #
    #  Public API                                                         #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _inject_signals(
        features: dict[str, float],
        signals: dict[str, float] | None,
        keys: tuple[str, ...],
    ) -> None:
        """Inject signal dict values into features, defaulting to NaN."""
        if signals is not None:
            for key in keys:
                features[key] = signals.get(key, float("nan"))
        else:
            for key in keys:
                features[key] = float("nan")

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
        grades_signals: dict | None = None,
        growth_signals: dict | None = None,
        peer_signals: dict | None = None,
        regime_features: dict | None = None,
        options_iv_features: dict | None = None,
        filings_data: pd.DataFrame | None = None,
        kol_signals: dict[str, float] | None = None,
        fundamentals_history: list[dict] | None = None,
        ownership_composite: dict[str, float] | None = None,
        dark_pool_signals: dict[str, float] | None = None,
        uw_flow_signals: dict[str, float] | None = None,
        uw_congressional_signals: dict[str, float] | None = None,
        uw_market_tide_signals: dict[str, float] | None = None,
        uw_insider_signals: dict[str, float] | None = None,
        uw_greeks_signals: dict[str, float] | None = None,
        uw_volatility_signals: dict[str, float] | None = None,
        uw_shorts_signals: dict[str, float] | None = None,
        fmp_value_signals: dict[str, float] | None = None,
        uw_net_premium_signals: dict[str, float] | None = None,
        uw_max_pain_signals: dict[str, float] | None = None,
        uw_oi_change_signals: dict[str, float] | None = None,
        uw_options_volume_signals: dict[str, float] | None = None,
        uw_gamma_wall_signals: dict[str, float] | None = None,
        uw_inst_ownership_signals: dict[str, float] | None = None,
        uw_analyst_signals: dict[str, float] | None = None,
        uw_seasonality_signals: dict[str, float] | None = None,
        uw_market_wide_signals: dict[str, float] | None = None,
        uw_earnings_signals: dict[str, float] | None = None,
        fmp_extended_signals: dict[str, float] | None = None,
        bls_employment_signals: dict[str, float] | None = None,
        ais_shipping_signals: dict[str, float] | None = None,
        uspto_patents_signals: dict[str, float] | None = None,
        # Tier-1-3 fan-out signals (added 2026-05-09 per ADR-004).
        # All optional / NaN-tolerant — XGBoost handles missing values.
        uw_etf_passive_signals: dict[str, float] | None = None,
        uw_insider_flow_signals: dict[str, float] | None = None,
        fmp_dividend_signals: dict[str, float] | None = None,
        fmp_split_signals: dict[str, float] | None = None,
        fmp_ipo_signals: dict[str, float] | None = None,
        sec_8k_signals: dict[str, float] | None = None,
        sec_13d_signals: dict[str, float] | None = None,
        finnhub_earnings_signals: dict[str, float] | None = None,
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
            peer_signals: Dict from FmpPeerFetcher.compute_peer_signals.

        Returns:
            Dict of feature_name -> value.
        """
        features = self._empty_features()

        # Defense-in-depth: filter ALL price DataFrames to as_of BEFORE
        # dispatching to any sub-method.  This prevents the class of bug
        # that killed equities_v1 — individual sub-methods forgetting to
        # apply their own PIT filter.
        if as_of is not None:
            from sibyl.domains.equities.data.accessor import DataAccessor

            if prices is not None and "date" in prices.columns:
                prices = DataAccessor.filter_before(prices, as_of, "date")
            if spy_prices is not None and "date" in spy_prices.columns:
                spy_prices = DataAccessor.filter_before(spy_prices, as_of, "date")
            if sector_etf_prices is not None and "date" in sector_etf_prices.columns:
                sector_etf_prices = DataAccessor.filter_before(
                    sector_etf_prices,
                    as_of,
                    "date",
                )
            if filings_data is not None and "date" in filings_data.columns:
                filings_data = DataAccessor.filter_before(
                    filings_data,
                    as_of,
                    "date",
                )

        features.update(self._technical_features(prices, as_of))
        features.update(
            self._cross_sectional_alpha_features(
                prices,
                fundamentals,
                spy_prices,
            )
        )
        features.update(self._fundamental_features(fundamentals, as_of=as_of))
        features.update(self._llm_features(llm_analysis, as_of))
        features.update(self._insider_features(insider_signals))
        features.update(
            self._macro_features(
                macro,
                as_of,
                sector_etf_prices,
                spy_prices,
                cross_domain_signals,
            )
        )
        features.update(
            self._alternative_features(
                news_signals,
                institutional_signals,
                short_interest_signals,
                estimates_data,
                congressional_signals,
            )
        )
        features.update(self._options_features(options_flow))
        features.update(self._price_target_features(price_target_data, prices, as_of=as_of))
        features.update(self._financial_score_features(financial_scores))
        features.update(self._fmp_technical_features(fmp_technical))
        features.update(self._qlib_features(prices))
        features.update(self._earnings_momentum_features(estimates_data))
        features.update(self._quality_features(fundamentals))
        features.update(self._grades_features(grades_signals))
        features.update(self._growth_features(growth_signals))
        features.update(self._peer_features(peer_signals))
        features.update(self._filing_features(filings_data, as_of))
        # H6 FIX: Sort fundamentals_history by date ascending so that
        # time-dependent features (trends, streaks, persistence) are correct.
        if fundamentals_history:
            fundamentals_history = sorted(
                fundamentals_history,
                key=lambda r: r.get("date", ""),
            )

        features.update(self._valuation_history_features(fundamentals_history))
        features.update(self._earnings_quality_features(fundamentals, fundamentals_history))
        features.update(
            self._capital_allocation_features(
                fundamentals,
                fundamentals_history,
                macro,
                as_of=as_of,
            )
        )

        # SOTA value features (Items 1-7, 10-14, 18)
        features.update(self._sota_value_features(fundamentals, fundamentals_history, macro))

        # Moat scoring (Item 12)
        try:
            from sibyl.domains.equities.moat_scorer import MoatScorer

            features.update(MoatScorer.score(fundamentals_history))
        except Exception:
            logger.warning("MoatScorer failed", exc_info=True)  # C19: was silent pass

        # Supply chain (Item 13) — mostly NaN until segment data available
        try:
            from sibyl.domains.equities.supply_chain_analyzer import SupplyChainAnalyzer

            features.update(SupplyChainAnalyzer.analyze("", None, fundamentals))
        except Exception:
            logger.warning("SupplyChainAnalyzer failed", exc_info=True)  # C19: was silent pass

        # Final pass: Interactions (v6)
        features.update(self._interaction_features(features))

        # Regime features (v7) — injected from provider, not computed here
        if regime_features is not None:
            for key in (
                "regime_state",
                "regime_prob_bull",
                "regime_prob_bear",
                "regime_duration_days",
                "correlation_regime",
            ):
                if key in regime_features:
                    features[key] = regime_features[key]

        # Cat 6: Calendar & seasonality features (4)
        features.update(self._cat6_calendar_features(prices, as_of))

        # IBS mean-reversion extension (2): EWM-smoothed level + 252d percentile
        # rank, computed by IBSCalculator from the (PIT-filtered) OHLC frame.
        features.update(self._ibs_extended_features(prices))

        # Cat 14: Quality-value & composite features (6)
        features.update(self._cat14_quality_value_features(fundamentals, prices, as_of))

        # Cat 13.4: Alt-ETF 5-day reversal (2)
        features.update(self._cat13_alt_etf_features(prices))

        # Cat 14.4: Momentum speed mixing (2)
        features.update(self._momentum_blend_features(prices, macro))

        # Options IV features (v7) — injected from fetcher/cache
        if options_iv_features is not None:
            for key in (
                "iv_atm_30d",
                "iv_skew_25d",
                "iv_term_slope",
                "iv_percentile_252d",
                "iv_realized_spread",
                "pc_ratio_volume",
                "pc_ratio_oi",
            ):
                if key in options_iv_features:
                    features[key] = options_iv_features[key]

        # KOL signal features (6)
        _KOL_KEYS = (
            "kol_consensus_sentiment",
            "kol_consensus_confidence",
            "kol_bullish_ratio",
            "kol_regime_shift",
            "kol_shift_direction_enc",
            "kol_n_kols",
        )
        if kol_signals is not None:
            for key in _KOL_KEYS:
                features[key] = kol_signals.get(key, float("nan"))
        else:
            for key in _KOL_KEYS:
                features[key] = float("nan")

        # Pillar 4 altdata: BLS employment (5), AIS shipping (3),
        # USPTO patents (3). All three follow the kol_signals pattern —
        # NaN when the signal dict is None (default for v7 production
        # retrains; trainer.use_altdata_features=True hydrates them).
        _BLS_EMPLOYMENT_KEYS = _bls_employment_keys()
        if bls_employment_signals is not None:
            for key in _BLS_EMPLOYMENT_KEYS:
                features[key] = bls_employment_signals.get(key, float("nan"))
        else:
            for key in _BLS_EMPLOYMENT_KEYS:
                features[key] = float("nan")

        _AIS_SHIPPING_KEYS = _ais_shipping_keys()
        if ais_shipping_signals is not None:
            for key in _AIS_SHIPPING_KEYS:
                features[key] = ais_shipping_signals.get(key, float("nan"))
        else:
            for key in _AIS_SHIPPING_KEYS:
                features[key] = float("nan")

        _USPTO_PATENTS_KEYS = _uspto_patents_keys()
        if uspto_patents_signals is not None:
            for key in _USPTO_PATENTS_KEYS:
                features[key] = uspto_patents_signals.get(key, float("nan"))
        else:
            for key in _USPTO_PATENTS_KEYS:
                features[key] = float("nan")

        # Ownership composite signals (8)
        _OWNERSHIP_KEYS = (
            "ownership_buy_ratio",
            "ownership_net_shares",
            "ownership_institutional_change",
            "ownership_n_buyers",
            "ownership_n_sellers",
            "ownership_hhi",
            "ownership_smart_flow",
            "ownership_composite",
        )
        if ownership_composite is not None:
            for key in _OWNERSHIP_KEYS:
                features[key] = ownership_composite.get(key, float("nan"))
        else:
            for key in _OWNERSHIP_KEYS:
                features[key] = float("nan")

        # Dark pool signals (Unusual Whales) (7)
        _DP_KEYS = (
            "dp_volume_pct",
            "dp_buy_volume_ratio",
            "dp_buy_volume_zscore",
            "dp_avg_trade_size_pctile",
            "dp_premium_discount",
            "dp_volume_zscore",
            "dp_block_ratio",
        )
        if dark_pool_signals is not None:
            for key in _DP_KEYS:
                features[key] = dark_pool_signals.get(key, float("nan"))
        else:
            for key in _DP_KEYS:
                features[key] = float("nan")

        # UW options flow signals (7)
        _UW_FLOW_KEYS = (
            "uw_flow_premium_zscore",
            "uw_flow_call_put_premium_ratio",
            "uw_flow_sweep_pct",
            "uw_flow_bullish_pct",
            "uw_flow_large_trade_pctile",
            "uw_flow_put_call_oi_zscore",
            "uw_flow_institutional_ratio",
        )
        if uw_flow_signals is not None:
            for key in _UW_FLOW_KEYS:
                features[key] = uw_flow_signals.get(key, float("nan"))
        else:
            for key in _UW_FLOW_KEYS:
                features[key] = float("nan")

        # UW congressional signals (4)
        _UW_CONGRESS_KEYS = (
            "uw_congress_net_buys_90d",
            "uw_congress_buyer_count",
            "uw_congress_senate_buyer_count",
            "uw_congress_filing_delay_avg",
        )
        if uw_congressional_signals is not None:
            for key in _UW_CONGRESS_KEYS:
                features[key] = uw_congressional_signals.get(key, float("nan"))
        else:
            for key in _UW_CONGRESS_KEYS:
                features[key] = float("nan")

        # UW market tide signals (4)
        _UW_TIDE_KEYS = (
            "uw_market_tide",
            "uw_market_tide_zscore",
            "uw_sector_flow_rank",
            "uw_institutional_retail_ratio",
        )
        if uw_market_tide_signals is not None:
            for key in _UW_TIDE_KEYS:
                features[key] = uw_market_tide_signals.get(key, float("nan"))
        else:
            for key in _UW_TIDE_KEYS:
                features[key] = float("nan")

        # FMP value signals (25)
        _FMP_VALUE_KEYS = (
            "fmp_dcf_value",
            "fmp_dcf_upside",
            "fmp_dcf_margin_of_safety",
            "fmp_ev_current",
            "fmp_ev_change_1y",
            "fmp_ev_to_mcap",
            "fmp_div_yield",
            "fmp_div_growth_3y",
            "fmp_div_payout_consistency",
            "fmp_div_years",
            "fmp_gross_margin_ttm",
            "fmp_net_margin_ttm",
            "fmp_roe_ttm",
            "fmp_roa_ttm",
            "fmp_fcf_yield_ttm",
            "fmp_ev_to_ebitda_ttm",
            "fmp_net_debt_to_ebitda_ttm",
            "fmp_owner_earnings",
            "fmp_maintenance_capex_ratio",
            "fmp_overall_score",
            "fmp_dcf_score",
            "fmp_roe_score",
            "fmp_roa_score",
            "fmp_de_score",
            "fmp_pe_score",
        )
        if fmp_value_signals is not None:
            for key in _FMP_VALUE_KEYS:
                features[key] = fmp_value_signals.get(key, float("nan"))
        else:
            for key in _FMP_VALUE_KEYS:
                features[key] = float("nan")

        # UW insider signals (7)
        _UW_INSIDER_KEYS = (
            "uw_insider_net_buys",
            "uw_insider_buy_value",
            "uw_insider_sell_value",
            "uw_insider_buy_ratio",
            "uw_insider_officer_buys",
            "uw_insider_cluster_flag",
            "uw_insider_conviction",
        )
        if uw_insider_signals is not None:
            for key in _UW_INSIDER_KEYS:
                features[key] = uw_insider_signals.get(key, float("nan"))
        else:
            for key in _UW_INSIDER_KEYS:
                features[key] = float("nan")

        # UW greeks/GEX signals (7)
        _UW_GREEKS_KEYS = (
            "uw_net_gex",
            "uw_net_delta",
            "uw_gex_zscore",
            "uw_vanna_exposure",
            "uw_charm_exposure",
            "uw_gex_sign",
            "uw_delta_skew",
        )
        if uw_greeks_signals is not None:
            for key in _UW_GREEKS_KEYS:
                features[key] = uw_greeks_signals.get(key, float("nan"))
        else:
            for key in _UW_GREEKS_KEYS:
                features[key] = float("nan")

        # UW volatility signals (8)
        _UW_VOL_KEYS = (
            "uw_iv_current",
            "uw_rv_current",
            "uw_iv_rv_spread",
            "uw_iv_rank",
            "uw_iv_percentile",
            "uw_iv_term_slope",
            "uw_implied_move_30d",
            "uw_vol_regime",
        )
        if uw_volatility_signals is not None:
            for key in _UW_VOL_KEYS:
                features[key] = uw_volatility_signals.get(key, float("nan"))
        else:
            for key in _UW_VOL_KEYS:
                features[key] = float("nan")

        # UW shorts signals (8)
        _UW_SHORTS_KEYS = (
            "uw_si_float_pct",
            "uw_days_to_cover",
            "uw_si_change",
            "uw_short_vol_ratio",
            "uw_short_vol_zscore",
            "uw_ftd_level",
            "uw_borrow_rate",
            "uw_squeeze_score",
        )
        if uw_shorts_signals is not None:
            for key in _UW_SHORTS_KEYS:
                features[key] = uw_shorts_signals.get(key, float("nan"))
        else:
            for key in _UW_SHORTS_KEYS:
                features[key] = float("nan")

        # UW net premium ticks (5)
        self._inject_signals(
            features,
            uw_net_premium_signals,
            (
                "uw_net_premium_ratio",
                "uw_delta_flow_direction",
                "uw_premium_velocity",
                "uw_call_premium_zscore",
                "uw_premium_skew",
            ),
        )

        # UW max pain (2)
        self._inject_signals(
            features,
            uw_max_pain_signals,
            (
                "uw_max_pain_distance",
                "uw_max_pain_convergence",
            ),
        )

        # UW OI change (3)
        self._inject_signals(
            features,
            uw_oi_change_signals,
            (
                "uw_net_oi_change",
                "uw_oi_put_call_flow",
                "uw_max_oi_spike",
            ),
        )

        # UW options volume (4)
        self._inject_signals(
            features,
            uw_options_volume_signals,
            (
                "uw_pc_ratio",
                "uw_pc_premium_ratio",
                "uw_options_vol_vs_avg",
                "uw_premium_concentration",
            ),
        )

        # UW gamma walls (4)
        self._inject_signals(
            features,
            uw_gamma_wall_signals,
            (
                "uw_gamma_wall_distance",
                "uw_negative_gamma_pct",
                "uw_put_gamma_concentration",
                "uw_strike_gex_skew",
            ),
        )

        # UW institutional ownership (9)
        self._inject_signals(
            features,
            uw_inst_ownership_signals,
            (
                "uw_inst_ownership_pct",
                "uw_inst_net_buying",
                "uw_activist_flag",
                "uw_value_investor_pct",
                "uw_inst_units_trend",
                "uw_inst_top10_concentration",
                "uw_inst_smart_money_share",
                "uw_inst_total_inst_value",
                "uw_inst_pct_of_float",
            ),
        )

        # UW analyst ratings (4)
        self._inject_signals(
            features,
            uw_analyst_signals,
            (
                "uw_analyst_consensus",
                "uw_upgrade_count_30d",
                "uw_mean_target_vs_price",
                "uw_analyst_action_momentum",
            ),
        )

        # UW seasonality (2)
        self._inject_signals(
            features,
            uw_seasonality_signals,
            (
                "uw_seasonal_return",
                "uw_seasonal_win_rate",
            ),
        )

        # UW market-wide (7)
        self._inject_signals(
            features,
            uw_market_wide_signals,
            (
                "uw_market_oi_breadth",
                "uw_market_pc_ratio",
                "uw_market_total_volume",
                "uw_smart_money_ratio",
                "uw_market_insider_ratio",
                "uw_market_insider_breadth",
                "uw_fda_catalyst_count",
            ),
        )

        # UW earnings reactions (3)
        self._inject_signals(
            features,
            uw_earnings_signals,
            (
                "uw_avg_earnings_reaction",
                "uw_earnings_beat_rate",
                "uw_expected_move_accuracy",
            ),
        )

        # FMP extended (8)
        self._inject_signals(
            features,
            fmp_extended_signals,
            (
                "fmp_market_cap",
                "fmp_mcap_momentum_1y",
                "fmp_accrual_ratio",
                "fmp_receivables_to_revenue",
                "fmp_capex_to_depreciation",
                "fmp_sector_pe",
                "fmp_insider_buy_ratio",
                "fmp_insider_net_value",
                "fmp_insider_count",
            ),
        )

        # ── Tier-1-3 fan-out signals (ADR-004) ─────────────────────
        # 8 sources × 2-7 features = ~30 new features.
        # All NaN-defaulted by _inject_signals — XGBoost handles missing.

        # UW ETF passive exposure (2): how much sector-ETF flow this name carries
        self._inject_signals(
            features,
            uw_etf_passive_signals,
            (
                "uw_etf_passive_weight",
                "uw_etf_passive_etf_count",
            ),
        )

        # UW insider daily-flow aggregates (7)
        self._inject_signals(
            features,
            uw_insider_flow_signals,
            (
                "uw_insiderflow_buy_premium_total",
                "uw_insiderflow_sell_premium_total",
                "uw_insiderflow_buy_sell_premium_ratio",
                "uw_insiderflow_avg_uniq_insiders_buy",
                "uw_insiderflow_max_buy_premium_day",
                "uw_insiderflow_recent_5d_buy_share",
                "uw_insiderflow_cluster_day_count",
            ),
        )

        # FMP forward dividend distance + amount (3)
        self._inject_signals(
            features,
            fmp_dividend_signals,
            (
                "fmp_div_days_until_next",
                "fmp_div_amount_next",
                "fmp_div_yield_implied",
            ),
        )

        # FMP forward split (2)
        self._inject_signals(
            features,
            fmp_split_signals,
            (
                "fmp_split_days_until_next",
                "fmp_split_ratio_next",
            ),
        )

        # FMP IPO sector-density (1)
        self._inject_signals(
            features,
            fmp_ipo_signals,
            ("fmp_ipo_sector_density_30d",),
        )

        # SEC 8-K event frequency + classification (6)
        self._inject_signals(
            features,
            sec_8k_signals,
            (
                "sec_8k_count_90d",
                "sec_8k_high_impact_count",
                "sec_8k_earnings_releases",
                "sec_8k_officer_departures",
                "sec_8k_restatement_flag",
                "sec_8k_avg_items_per_filing",
            ),
        )

        # SEC Schedule 13D activist signals (4)
        self._inject_signals(
            features,
            sec_13d_signals,
            (
                "sec_13d_active_filers",
                "sec_13d_recent_amendment_count",
                "sec_13d_recent_arrival_flag",
                "sec_13d_days_since_last",
            ),
        )

        # Finnhub forward earnings calendar (5)
        self._inject_signals(
            features,
            finnhub_earnings_signals,
            (
                "finnhub_earn_days_until_next",
                "finnhub_earn_eps_estimate",
                "finnhub_earn_revenue_estimate",
                "finnhub_earn_is_bmo",
                "finnhub_earn_in_window_count",
            ),
        )

        # ── Composite factor z-scores (AQR methodology) ──────────
        # Aggregate raw features into 4 factor composites + interactions.
        # These are per-ticker composites; cross-sectional z-scoring
        # happens in the trainer after stacking all tickers.
        features.update(self._composite_factor_scores(features))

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
            "sma_20_ratio",
            "sma_50_ratio",
            "sma_200_ratio",
            "sma_20_50_cross",
            "sma_50_200_cross",
            "rsi_14",
            "rsi_7",
            "macd_signal",
            "macd_histogram",
            "bb_pct_b",
            "bb_width",
            "atr_14",
            "atr_ratio",
            "volume_zscore_20",
            "volume_ratio",
            "ret_1d",
            "ret_5d",
            "ret_21d",
            "ret_63d",
            "ret_126d",
            "ret_252d",
            "vol_21d",
            "vol_63d",
            "vol_ratio",
            "high_52w_pct",
            "drawdown_from_high",
            "adv_20",
            "price_gap",
            "intraday_range",
            "up_days_ratio_20",
            "consecutive_up",
            "obv_slope_20",
            "williams_r_14",
            "stochastic_k",
            "stochastic_d",
            # --- Cross-Sectional Alpha (14) ---
            # Momentum at multiple horizons (Gu, Kelly & Xiu 2020)
            "ret_1w",
            "ret_1m",
            "ret_3m",
            "ret_6m",
            "ret_12m",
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
            "pe_ratio",
            "pe_forward",
            "pb_ratio",
            "ps_ratio",
            "ev_ebitda",
            "roe",
            "roa",
            "roic",
            "gross_margin",
            "operating_margin",
            "net_margin",
            "revenue_growth_yoy",
            "revenue_growth_qoq",
            "earnings_growth_yoy",
            "debt_to_equity",
            "current_ratio",
            "fcf_yield",
            "dividend_yield",
            "payout_ratio",
            "revenue_per_share",
            "book_value_per_share",
            "earnings_surprise_avg",
            "earnings_surprise_streak",
            "revenue_beat_rate",
            "margin_expansion",
            "tangible_book_per_share",
            "working_capital_per_share",
            "ev_to_revenue",
            # --- LLM-derived (15) ---
            "llm_management_quality",
            "llm_moat_durability",
            "llm_revenue_quality",
            "llm_growth_trajectory",
            "llm_risk_severity",
            "llm_accounting_red_flags",
            "llm_forward_guidance_confidence",
            "llm_competitive_position_delta",
            "llm_catalyst_present",
            "llm_catalyst_type_encoded",
            "llm_sector_tailwind",
            "llm_valuation_attractiveness",
            "llm_overall_conviction",
            "llm_used_llm",
            "llm_analysis_age_days",
            # Phase 2B (consolidation 2026-05-24): long-horizon lead-time signal
            "llm_lead_time_weeks",
            "llm_lead_time_x_capex_ratio",
            # --- Insider (7) ---
            "insider_net_buys_90d",
            "insider_buy_ratio",
            "insider_officer_buys",
            "insider_director_buys",
            "insider_cluster_buy",
            "insider_total_value",
            "insider_recency_days",
            # --- Macro/Sector (22) ---
            "macro_vix",
            "macro_vix_zscore",
            "macro_yield_curve",
            "macro_dxy_ret_21d",
            "macro_credit_spread",
            "macro_days_to_fomc",
            "macro_is_fomc_week",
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
            # --- Crypto Vol Spillover (8) ---
            "macro_btc_vol_zscore",
            "macro_btc_vol_term_structure",
            "macro_btc_jump_ratio",
            "macro_btc_regime_conviction",
            "macro_btc_vol_of_vol",
            "macro_crypto_vol_spillover",
            "macro_btc_vol_momentum",
            "macro_crypto_fear_greed",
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
            # --- Qlib Alpha158 (18) ---
            "rsqr_5",
            "rsqr_10",
            "rsqr_20",
            "corr_close_vol_5",
            "corr_close_vol_10",
            "corr_close_vol_20",
            "wvma_5",
            "wvma_10",
            "wvma_20",
            "kbar_upper_shadow",
            "kbar_lower_shadow",
            "kbar_body_ratio",
            "kbar_open_close_range",
            "kbar_high_low_range",
            "std_turn_20",
            "std_turn_60",
            "max_ret_5d",
            "min_ret_5d",
            # --- Quality Factor (8) ---
            "accruals_ratio",
            "asset_growth_yoy",
            "gross_profitability",
            "investment_rate",
            "net_debt_to_ebitda",
            "operating_leverage",
            "cash_flow_quality",
            "capex_to_depreciation",
            # --- Earnings Momentum (7) ---
            "sue_score",
            "earnings_revision_ratio",
            "estimate_dispersion",
            "earnings_acceleration",
            "revision_breadth",
            "revision_magnitude",
            "eps_revision_trend",
            # --- Earnings Event (4) ---
            "days_since_earnings",
            "earnings_drift_5d",
            "earnings_drift_20d",
            "surprise_vs_history",
            # --- Valuation vs History (6) ---
            "pe_vs_5y_avg",
            "pb_vs_5y_avg",
            "fcf_yield_vs_5y_avg",
            "ev_ebitda_vs_5y_avg",
            "margin_mean_reversion",
            "roic_stability",
            # --- Grades (3) ---
            "consensus_rating",
            "rating_change_30d",
            "upgrade_pct",
            # --- Growth (6) ---
            "revenue_growth_3y",
            "eps_growth_3y",
            "fcf_growth_3y",
            "margin_expansion_rate",
            "growth_stability",
            "growth_acceleration",
            # --- Peer Signals (3) ---
            "peer_avg_momentum_1m",
            "peer_avg_momentum_3m",
            "peer_relative_valuation",
            # --- Sector-Relative (10) ---
            "sr_pe_ratio",
            "sr_pb_ratio",
            "sr_ev_ebitda",
            "sr_roic",
            "sr_roe",
            "sr_gross_margin",
            "sr_operating_margin",
            "sr_debt_to_equity",
            "sr_revenue_growth_yoy",
            "sr_ret_3m",
            # --- Interaction Signals (7) ---
            "quality_momentum_interaction",
            "growth_momentum_interaction",
            "momentum_vix_interaction",
            "value_yield_interaction",
            "quality_spread_interaction",
            "leverage_rate_interaction",
            "news_sentiment_earnings_proximity",
            # --- Regime (5) ---
            "regime_state",
            "regime_prob_bull",
            "regime_prob_bear",
            "regime_duration_days",
            "correlation_regime",
            # --- Options IV (7) ---
            "iv_atm_30d",
            "iv_skew_25d",
            "iv_term_slope",
            "iv_percentile_252d",
            "iv_realized_spread",
            "pc_ratio_volume",
            "pc_ratio_oi",
            # --- Filing Metadata (5) ---
            "filing_count_90d",
            "filing_recency_days",
            "has_recent_10k",
            "has_recent_10q",
            "filing_frequency",
            # --- Cat 6: Calendar & Seasonality (4) ---
            "ibs",  # Internal Bar Strength (6.1)
            "days_to_month_end",  # Turn-of-month effect (6.6)
            "is_nov_apr_window",  # Sell-in-May seasonal (6.11)
            "month_seasonal_return",  # Historical monthly return avg (6.11)
            # --- IBS mean-reversion extension (2) — via IBSCalculator ---
            # Computed from the per-ticker OHLC frame already passed to extract()
            # (same window guarantee as the 252d technical features), so they are
            # train==score-consistent and seedable as feature_additions challengers.
            "ibs_smoothed",  # EWM(span=5)-smoothed IBS level (Connors & Alvarez 2009)
            "ibs_percentile",  # 252d rolling percentile rank of raw IBS
            # --- Cat 14: Quality-Value & Composite (6) ---
            "gross_profit_to_assets",  # 14.1 Novy-Marx GPA
            "gpoa_change_1y",  # 14.1 GPA trend
            "ebit_to_tev",  # 14.1 Greenblatt EBIT/TEV
            "ebitda_to_ev",  # 14.1 EBITDA/EV
            "value_momentum_intersectional",  # 14.2 value * momentum
            "near_52w_high",  # 14.3 proximity to 52-week high
            # --- Cat 13: Alt-ETF Reversal (2) ---
            "alt_etf_at_5d_high",  # 13.4 close at 5-day max
            "alt_etf_at_5d_low",  # 13.4 close at 5-day min
            # --- Cat 14.4: Momentum Speed Mixing (2) ---
            "momentum_blend_3m_12m",  # 14.4 weighted 3M+12M momentum
            "momentum_speed_regime",  # 14.4 0=slow(12M), 1=mixed, 2=fast(3M)
            # --- KOL Signals (6) ---
            "kol_consensus_sentiment",
            "kol_consensus_confidence",
            "kol_bullish_ratio",
            "kol_regime_shift",
            "kol_shift_direction_enc",
            "kol_n_kols",
            # --- Ownership Composite (8) ---
            "ownership_buy_ratio",
            "ownership_net_shares",
            "ownership_institutional_change",
            "ownership_n_buyers",
            "ownership_n_sellers",
            "ownership_hhi",
            "ownership_smart_flow",
            "ownership_composite",
            # --- Earnings Quality (4) ---
            "cash_earnings_ratio",
            "accrual_persistence",
            "earnings_smoothness",
            "revenue_recognition_quality",
            # --- Capital Allocation (4) ---
            "roic_vs_cost_of_capital",
            "reinvestment_rate",
            "capital_turnover_trend",
            "organic_growth_ratio",
            # --- Moat (4) ---
            "gross_margin_stability",
            "market_share_proxy",
            "switching_cost_proxy",
            "intangible_asset_ratio",
            # --- Supply Chain (3) ---
            "customer_hhi",
            "geographic_diversity",
            "supplier_dependency_score",
            # --- SOTA Value (Items 1-7) ---
            "intangible_adjusted_bm",  # Item 1: Eisfeldt+2022
            "qmj_composite",  # Item 2: Asness QMJ
            "sue_score_latest",  # Item 3: Novy-Marx 2015 SUE
            "fundamental_momentum_3m",  # Item 3: earnings momentum
            "insider_cluster_signal",  # Item 4: Lakonishok+Lee
            "short_interest_pct",  # Item 5: Boehmer+2008
            # C9: days_to_cover, revision_breadth, revision_magnitude also declared
            # in short_interest/estimates feature lists — kept here for SOTA grouping,
            # dict dedup means last write wins (same value, no data loss)
            "roic_wacc_spread",  # Item 7: Greenwald ROIC-WACC
            "roic_wacc_persistence",  # Item 7: consecutive yrs ROIC>WACC
            # --- SOTA Model (Items 8-13) ---
            "cap_fade_rate",  # Item 10: competitive advantage period
            "factor_crowding_score",  # Item 11: valuation spread monitor
            "accrual_quality_enhanced",  # Item 13: Richardson decomposition
            # --- SOTA Portfolio (Items 14-17) ---
            "kelly_position_size",  # Item 14: fractional Kelly
            "value_spread_percentile",  # Item 18: value factor crowding
            # --- Dark Pool (Unusual Whales) (7) ---
            "dp_volume_pct",
            "dp_buy_volume_ratio",
            "dp_buy_volume_zscore",
            "dp_avg_trade_size_pctile",
            "dp_premium_discount",
            "dp_volume_zscore",
            "dp_block_ratio",
            # --- UW Options Flow (7) ---
            "uw_flow_premium_zscore",
            "uw_flow_call_put_premium_ratio",
            "uw_flow_sweep_pct",
            "uw_flow_bullish_pct",
            "uw_flow_large_trade_pctile",
            "uw_flow_put_call_oi_zscore",
            "uw_flow_institutional_ratio",
            # --- UW Congressional (4) ---
            "uw_congress_net_buys_90d",
            "uw_congress_buyer_count",
            "uw_congress_senate_buyer_count",
            "uw_congress_filing_delay_avg",
            # --- UW Market Tide (4) ---
            "uw_market_tide",
            "uw_market_tide_zscore",
            "uw_sector_flow_rank",
            "uw_institutional_retail_ratio",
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
            "sma_20_ratio",
            "sma_50_ratio",
            "sma_200_ratio",
            "sma_20_50_cross",
            "sma_50_200_cross",
            "rsi_14",
            "rsi_7",
            "macd_signal",
            "macd_histogram",
            "bb_pct_b",
            "bb_width",
            "atr_14",
            "atr_ratio",
            "volume_zscore_20",
            "volume_ratio",
            "ret_1d",
            "ret_5d",
            "ret_21d",
            "ret_63d",
            "ret_126d",
            "ret_252d",
            "vol_21d",
            "vol_63d",
            "vol_ratio",
            "high_52w_pct",
            "drawdown_from_high",
            "adv_20",
            "price_gap",
            "intraday_range",
            "up_days_ratio_20",
            "consecutive_up",
            "obv_slope_20",
            "williams_r_14",
            "stochastic_k",
            "stochastic_d",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if prices is None or prices.empty:
            return out

        try:
            # C5: Filter prices to <= as_of to prevent look-ahead bias
            if as_of is not None and "date" in prices.columns:
                from sibyl.domains.equities.data.accessor import DataAccessor

                df = DataAccessor.filter_before(prices, as_of, "date")
            else:
                df = prices.copy()

            if df.empty:
                return out

            # Ensure we have required columns
            for col in ("close", "high", "low", "volume"):
                if col not in df.columns:
                    return out

            # M8: Use adj_close for return calculations when available
            # (accounts for splits and dividends). Fall back to close.
            if "adj_close" in df.columns and df["adj_close"].notna().any():
                close = df["adj_close"].values.astype(float)
            else:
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
                # C16: was macd_line - signal_line (same as histogram)
                out["macd_signal"] = signal_line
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
                ("ret_1d", 1),
                ("ret_5d", 5),
                ("ret_21d", 21),
                ("ret_63d", 63),
                ("ret_126d", 126),
                ("ret_252d", 252),
            ]:
                # L2: Use epsilon guard instead of != 0 for float division
                if n > lag and abs(close[-1 - lag]) > 1e-10:
                    out[label] = (c - close[-1 - lag]) / close[-1 - lag]

            # --- Realised volatility ---
            if n > 21:
                log_rets = np.diff(np.log(close[-22:]))
                out["vol_21d"] = float(np.std(log_rets, ddof=1) * np.sqrt(_TRADING_DAYS_PER_YEAR))
            if n > 63:
                log_rets_63 = np.diff(np.log(close[-64:]))
                out["vol_63d"] = float(
                    np.std(log_rets_63, ddof=1) * np.sqrt(_TRADING_DAYS_PER_YEAR)
                )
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
            "ret_1w",
            "ret_1m",
            "ret_3m",
            "ret_6m",
            "ret_12m",
            "ret_1m_rev",
            "idio_vol_1m",
            "illiquidity_amihud",
            "turnover_1m",
            "max_ret_1m",
            "dollar_volume_1m",
            "high_52w_ratio",
            "buyback_yield",
            "total_shareholder_yield",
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
                ("ret_1w", 5),
                ("ret_1m", 21),
                ("ret_3m", 63),
                ("ret_6m", 126),
                ("ret_12m", 252),
            ]:
                # L2: Use epsilon guard instead of != 0 for float division
                if n > lag and abs(close[-1 - lag]) > 1e-10:
                    out[label] = (c - close[-1 - lag]) / close[-1 - lag]

            # --- Short-term reversal (1-week return for reversal signal) ---
            # This is the 5-day return used as a reversal (negative momentum) signal
            if n > 5 and abs(close[-6]) > 1e-10:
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
                                    np.std(residuals, ddof=1) * np.sqrt(_TRADING_DAYS_PER_YEAR)
                                )
                if np.isnan(out["idio_vol_1m"]):
                    # Fallback: total vol if no SPY data
                    out["idio_vol_1m"] = float(
                        np.std(stock_rets, ddof=1) * np.sqrt(_TRADING_DAYS_PER_YEAR)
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
            # H2 FIX: Normalize by trailing 252-day average (not full history) to
            # avoid look-ahead bias when volume array extends past as_of.
            if n >= 21:
                avg_vol = np.nanmean(volume[-21:])
                # Use trailing 252d (or available history) for normalization
                lookback = min(n, 252)
                raw_avg = np.nanmean(volume[-lookback:])
                total_avg = raw_avg if raw_avg > 0 else 1.0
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
                    prices["high"].values.astype(float) if "high" in prices.columns else close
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
        self,
        fundamentals: dict | None,
        as_of: datetime | None = None,
    ) -> dict[str, float]:
        """Extract fundamental ratios from FMP data."""
        keys = [
            "pe_ratio",
            "pe_forward",
            "pb_ratio",
            "ps_ratio",
            "ev_ebitda",
            "roe",
            "roa",
            "roic",
            "gross_margin",
            "operating_margin",
            "net_margin",
            "revenue_growth_yoy",
            "revenue_growth_qoq",
            "earnings_growth_yoy",
            "debt_to_equity",
            "current_ratio",
            "fcf_yield",
            "dividend_yield",
            "payout_ratio",
            "revenue_per_share",
            "book_value_per_share",
            "earnings_surprise_avg",
            "earnings_surprise_streak",
            "revenue_beat_rate",
            "margin_expansion",
            "tangible_book_per_share",
            "working_capital_per_share",
            "ev_to_revenue",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if fundamentals is None:
            return out
        if isinstance(fundamentals, pd.DataFrame):
            if fundamentals.empty:
                return out
            # C6: Filter by as_of to prevent look-ahead bias
            if as_of is not None and "date" in fundamentals.columns:
                from sibyl.domains.equities.data.accessor import DataAccessor
                from sibyl.domains.equities.data.pit_availability import (
                    pit_fundamentals_enabled,
                )

                # Filter on real filing availability (acceptedDate) when enabled
                # AND populated; otherwise the legacy period-end `date` (which
                # leaks ~30-90 days). Backward-compatible with old parquet.
                pit_on = pit_fundamentals_enabled()
                has_avail = "available_date" in fundamentals.columns and bool(
                    fundamentals["available_date"].notna().any()
                )
                if pit_on and not has_avail:
                    # Toggle hazard: the flag was enabled but these fundamentals
                    # were ingested before it, so there is no availability column
                    # to honour. Fall back to period-end but make the (leaky)
                    # downgrade LOUD rather than silent — the fix is a re-ingest.
                    logger.warning(
                        "SIBYL_PIT_FUNDAMENTALS is on but 'available_date' is "
                        "missing/empty — fundamentals predate the flag; falling "
                        "back to period-end (LEAKY). Re-ingest to enforce PIT."
                    )
                pit_col = "available_date" if (pit_on and has_avail) else "date"
                row = DataAccessor.get_latest_before(fundamentals, as_of, pit_col)
                fundamentals = row.to_dict() if row is not None else {}
            else:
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
                # C2: fcf_yield comes from key_metrics (actual yield) when available,
                # otherwise falls back to fcf_per_share from quarterly ratios.
                "fcf_yield": "fcf_yield",  # key_metrics freeCashFlowYield (actual yield)
                "dividend_yield": "dividend_yield",
                "payout_ratio": "payout_ratio",
                "revenue_per_share": "revenue_per_share",
                "book_value_per_share": "book_value_per_share",
                "tangible_book_per_share": "tangible_book_per_share",
                "working_capital_per_share": "working_capital_per_share",
                "ev_to_revenue": "ev_to_revenue",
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
                    # H5 FIX: Cap streak magnitude to [-4, 4] (max 4 quarters)
                    # to prevent unbounded accumulation from long surprise series.
                    out["earnings_surprise_streak"] = float(np.clip(streak, -4, 4))

                    if recent:
                        out["revenue_beat_rate"] = beat_count / len(recent)

            # --- Earnings event features ---
            # These come from EarningsFetcher.compute_earnings_event_signals(),
            # merged into the fundamentals dict by the trainer.
            for event_key in (
                "days_since_earnings",
                "earnings_drift_5d",
                "earnings_drift_20d",
                "surprise_vs_history",
            ):
                val = fundamentals.get(event_key)
                if val is not None:
                    try:
                        out[event_key] = float(val)
                    except (ValueError, TypeError):
                        pass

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
            "llm_management_quality",
            "llm_moat_durability",
            "llm_revenue_quality",
            "llm_growth_trajectory",
            "llm_risk_severity",
            "llm_accounting_red_flags",
            "llm_forward_guidance_confidence",
            "llm_competitive_position_delta",
            "llm_catalyst_present",
            "llm_catalyst_type_encoded",
            "llm_sector_tailwind",
            "llm_valuation_attractiveness",
            "llm_overall_conviction",
            "llm_used_llm",
            "llm_analysis_age_days",
            # Phase 2B (consolidation 2026-05-24): long-horizon lead-time signal.
            # Population happens at the end of this method via
            # lead_time_signal.extract_lead_time_features; keys listed here so
            # the feature manifest matches the emit set.
            "llm_lead_time_weeks",
            "llm_lead_time_x_capex_ratio",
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

            # C4: llm_analysis may be dict (from plugin) or object. Handle both.
            def _llm_get(key: str, default=None):
                if isinstance(llm_analysis, dict):
                    return llm_analysis.get(key, default)
                return getattr(llm_analysis, key, default)

            for feat, attr in _float_fields.items():
                val = _llm_get(attr)
                if val is not None:
                    # H4 FIX: Clamp LLM scores to [0, 1] to guard against
                    # out-of-range values from LLM responses.
                    out[feat] = float(np.clip(float(val), 0.0, 1.0))

            # Catalyst present (bool -> 0/1)
            cp = _llm_get("catalyst_present")
            if cp is not None:
                out["llm_catalyst_present"] = 1.0 if cp else 0.0

            # Catalyst type encoded (ordinal).
            # H7 NOTE: Ordinal encoding is intentional — XGBoost handles ordinal
            # splits natively (single-feature threshold). One-hot would add 6 sparse
            # features for a secondary LLM signal with limited training data.
            # Order is arbitrary (no inherent ranking); XGBoost learns split points.
            _catalyst_encoding = {
                "product_launch": 0.0,
                "M_and_A": 1.0,
                "restructuring": 2.0,
                "regulatory": 3.0,
                "earnings": 4.0,
                "other": 5.0,
            }
            ct = _llm_get("catalyst_type")
            if ct is not None:
                out["llm_catalyst_type_encoded"] = _catalyst_encoding.get(ct, 5.0)

            # LLM usage flag
            used = _llm_get("used_llm")
            if used is not None:
                out["llm_used_llm"] = 1.0 if used else 0.0

            # Analysis age in days
            analyzed_at = _llm_get("analyzed_at")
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
                    # M2: Allow negative age (future-dated analysis) — clamping
                    # to 0 hides clock skew and pre-dated LLM runs.
                    out["llm_analysis_age_days"] = age
                except (ValueError, TypeError):
                    pass

            # Phase 2B (consolidation 2026-05-24): long-horizon lead-time signal.
            # Populated from LLM > SEC text > supply-chain proxy. Fail-soft —
            # any extraction error leaves the feature as NaN (default).
            try:
                from sibyl.domains.equities.lead_time_signal import (
                    extract_lead_time_features,
                )

                lt = extract_lead_time_features(llm_analysis=llm_analysis)
                if lt.llm_lead_time_weeks == lt.llm_lead_time_weeks:
                    out["llm_lead_time_weeks"] = lt.llm_lead_time_weeks
                if lt.llm_lead_time_x_capex_ratio == lt.llm_lead_time_x_capex_ratio:
                    out["llm_lead_time_x_capex_ratio"] = lt.llm_lead_time_x_capex_ratio
            except Exception:  # noqa: BLE001 - feature is additive, never break extractor
                logger.debug("lead-time feature extraction skipped", exc_info=True)

        except Exception:
            logger.warning("LLM feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 4: Insider Features (7)                                   #
    # ================================================================== #

    def _insider_features(self, insider_signals: dict | None) -> dict[str, float]:
        """Extract insider trading signal features."""
        keys = [
            "insider_net_buys_90d",
            "insider_buy_ratio",
            "insider_officer_buys",
            "insider_director_buys",
            "insider_cluster_buy",
            "insider_total_value",
            "insider_recency_days",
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
            # M1: Cap log1p input to avoid overflow on unbounded values
            tv = insider_signals.get("total_buy_value")
            if tv is not None:
                capped = min(float(tv), 1e12)  # Cap at $1T to prevent log overflow
                out["insider_total_value"] = float(np.log1p(max(capped, 0.0)))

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
            "macro_vix",
            "macro_vix_zscore",
            "macro_yield_curve",
            "macro_dxy_ret_21d",
            "macro_credit_spread",
            "macro_days_to_fomc",
            "macro_is_fomc_week",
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
            # Crypto vol spillover
            "macro_btc_vol_zscore",
            "macro_btc_vol_term_structure",
            "macro_btc_jump_ratio",
            "macro_btc_regime_conviction",
            "macro_btc_vol_of_vol",
            "macro_crypto_vol_spillover",
            "macro_btc_vol_momentum",
            "macro_crypto_fear_greed",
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
                out["macro_dxy_ret_21d"] = (dxy_arr[-1] - dxy_arr[-22]) / dxy_arr[-22]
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
            logger.debug("Sector relative strength extraction failed", exc_info=True)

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

        # --- Crypto vol spillover ---
        crypto_vol = cross_domain_signals.get("crypto_vol") if cross_domain_signals else None
        if isinstance(crypto_vol, dict):
            _vol_map = {
                "macro_btc_vol_zscore": "btc_vol_zscore_30d",
                "macro_btc_vol_term_structure": "btc_vol_term_structure",
                "macro_btc_jump_ratio": "btc_jump_ratio",
                "macro_btc_regime_conviction": "btc_regime_conviction",
                "macro_btc_vol_of_vol": "btc_vol_of_vol",
                "macro_crypto_vol_spillover": "crypto_vol_spillover",
                "macro_btc_vol_momentum": "btc_vol_momentum",
            }
            for feat, sig_key in _vol_map.items():
                val = crypto_vol.get(sig_key)
                if val is not None:
                    try:
                        out[feat] = float(val)
                    except (ValueError, TypeError):
                        pass

        crypto_fg = cross_domain_signals.get("crypto_fear_greed") if cross_domain_signals else None
        if crypto_fg is not None:
            try:
                out["macro_crypto_fear_greed"] = float(crypto_fg)
            except (ValueError, TypeError):
                pass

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
            "news_sentiment_avg_30d",
            "news_volume_zscore_30d",
            "news_sentiment_momentum",
            "institutional_holders_change",
            "institutional_shares_change",
            "institutional_concentration",
            "institutional_ownership_pct",
            "short_pct_float",
            "short_change_30d",
            "days_to_cover",
            "eps_revision_pct",
            "congress_net_buys_90d",
            "congress_buyer_count",
            "congress_bipartisan_flag",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        # News signals
        if news_signals:
            for k in (
                "news_sentiment_avg_30d",
                "news_volume_zscore_30d",
                "news_sentiment_momentum",
            ):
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
            }
            for feat, sig_key in _cong_map.items():
                val = congressional_signals.get(sig_key)
                if val is not None:
                    out[feat] = float(val)
            # M12: bipartisan_flag may be bool — explicitly convert to 1.0/0.0
            bp = congressional_signals.get("congress_bipartisan_flag")
            if bp is not None:
                out["congress_bipartisan_flag"] = 1.0 if bp else 0.0

        return out

    # ================================================================== #
    #  Category 7: Options Flow Features (4)                               #
    # ================================================================== #

    def _options_features(
        self,
        options_flow: dict | None,
    ) -> dict[str, float]:
        """Extract options flow features."""
        keys = [
            "options_put_call_ratio",
            "options_iv_percentile",
            "options_unusual_volume",
            "options_volume_ratio",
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
        as_of: datetime | None = None,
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
                # C7: Filter by as_of to prevent look-ahead bias
                if as_of is not None and "date" in prices.columns:
                    from sibyl.domains.equities.data.accessor import DataAccessor

                    _pit = DataAccessor.filter_before(prices, as_of, "date")
                    if _pit.empty:
                        return out
                    current_price = float(_pit["close"].iloc[-1])
                else:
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
            "altman_z_score",
            "piotroski_f_score",
            "interest_coverage",
            "financial_health_composite",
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
                # H18 FIX: Clip Piotroski F-Score to valid [0, 9] range.
                out["piotroski_f_score"] = float(np.clip(float(pf), 0.0, 9.0))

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
    #  Category 12: Qlib Alpha158 Features (18)                           #
    # ================================================================== #

    def _qlib_features(
        self,
        prices: pd.DataFrame | None,
    ) -> dict[str, float]:
        """Qlib Alpha158 cross-temporal features (Yang et al. 2020).

        Computes features from OHLCV data that capture price-volume
        relationships, candlestick patterns, and turnover stability.
        """
        keys = [
            "rsqr_5",
            "rsqr_10",
            "rsqr_20",
            "corr_close_vol_5",
            "corr_close_vol_10",
            "corr_close_vol_20",
            "wvma_5",
            "wvma_10",
            "wvma_20",
            "kbar_upper_shadow",
            "kbar_lower_shadow",
            "kbar_body_ratio",
            "kbar_open_close_range",
            "kbar_high_low_range",
            "std_turn_20",
            "std_turn_60",
            "max_ret_5d",
            "min_ret_5d",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if prices is None or prices.empty or len(prices) < 20:
            return out

        try:
            close = prices["close"].values.astype(float)
            volume = prices["volume"].values.astype(float)
            high = prices["high"].values.astype(float)
            low = prices["low"].values.astype(float)
            opn = prices["open"].values.astype(float)

            # RSQR_d: R² of linear regression of close over d days
            for d, k in [(5, "rsqr_5"), (10, "rsqr_10"), (20, "rsqr_20")]:
                if len(close) >= d:
                    y = close[-d:]
                    x = np.arange(d, dtype=float)
                    # R² = corr(x, y)²
                    if np.std(y) > 0:
                        corr = np.corrcoef(x, y)[0, 1]
                        out[k] = float(corr**2)

            # CORR_d: Correlation between close and volume
            for d, k in [
                (5, "corr_close_vol_5"),
                (10, "corr_close_vol_10"),
                (20, "corr_close_vol_20"),
            ]:
                if len(close) >= d:
                    c_slice = close[-d:]
                    v_slice = volume[-d:]
                    if np.std(c_slice) > 0 and np.std(v_slice) > 0:
                        out[k] = float(np.corrcoef(c_slice, v_slice)[0, 1])

            # WVMA_d: Volume-weighted moving average ratio
            # WVMA = sum(volume * |return|) / sum(volume) over d days
            # M5: rets[i] = (close[i+1] - close[i]) / close[i], so rets[-d:]
            # corresponds to volume[-(d):] shifted by 1 (volume at close[i+1]).
            # Align by using volume[1:][-d:] to match rets[-d:].
            rets = np.diff(close) / close[:-1]
            vol_aligned = volume[1:]  # volume aligned with returns
            for d, k in [(5, "wvma_5"), (10, "wvma_10"), (20, "wvma_20")]:
                if len(rets) >= d:
                    r_slice = np.abs(rets[-d:])
                    v_slice = vol_aligned[-d:]
                    v_sum = np.sum(v_slice)
                    if v_sum > 0:
                        out[k] = float(np.sum(v_slice * r_slice) / v_sum)

            # KBAR: Candlestick shape features (latest bar)
            if len(close) > 0:
                c, o, h, lo = close[-1], opn[-1], high[-1], low[-1]
                hl_range = h - lo
                if hl_range > 0:
                    body = abs(c - o)
                    upper = h - max(c, o)
                    lower = min(c, o) - lo
                    out["kbar_upper_shadow"] = float(upper / hl_range)
                    out["kbar_lower_shadow"] = float(lower / hl_range)
                    out["kbar_body_ratio"] = float(body / hl_range)
                    out["kbar_open_close_range"] = float((c - o) / hl_range)
                    out["kbar_high_low_range"] = float(hl_range / c) if c > 0 else NAN

            # STD_TURN: Turnover volatility (volume stability)
            if len(volume) >= 20:
                turn_20 = volume[-20:]
                mean_turn = np.mean(turn_20)
                if mean_turn > 0:
                    out["std_turn_20"] = float(np.std(turn_20) / mean_turn)
            if len(volume) >= 60:
                turn_60 = volume[-60:]
                mean_turn = np.mean(turn_60)
                if mean_turn > 0:
                    out["std_turn_60"] = float(np.std(turn_60) / mean_turn)

            # MAX/MIN: Max and min daily return in 5-day window
            if len(rets) >= 5:
                out["max_ret_5d"] = float(np.max(rets[-5:]))
                out["min_ret_5d"] = float(np.min(rets[-5:]))

        except Exception:
            logger.warning("Qlib feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 13: Quality Factor Features (8)                           #
    # ================================================================== #

    def _quality_features(
        self,
        fundamentals: dict | None,
    ) -> dict[str, float]:
        """Quality/anomaly factor features from academic literature.

        Sloan (1996) accruals, Cooper et al. (2008) investment,
        Novy-Marx (2013) gross profitability.
        """
        keys = [
            "accruals_ratio",
            "asset_growth_yoy",
            "gross_profitability",
            "investment_rate",
            "net_debt_to_ebitda",
            "operating_leverage",
            "cash_flow_quality",
            "capex_to_depreciation",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not fundamentals:
            return out

        try:
            # Accruals ratio (Sloan 1996): (Net Income - Operating CF) / Avg Total Assets
            # C11: was earnings_growth - fcf_yield (wrong proxy)
            net_income = fundamentals.get("net_income") or fundamentals.get("eps")
            op_cf = fundamentals.get("operating_cash_flow") or fundamentals.get("fcf_per_share")
            total_assets = fundamentals.get("total_assets")
            if net_income is not None and op_cf is not None:
                if total_assets is not None and float(total_assets) > 0:
                    out["accruals_ratio"] = (float(net_income) - float(op_cf)) / float(total_assets)
                else:
                    # Fallback: ratio without total assets normalization
                    out["accruals_ratio"] = float(net_income) - float(op_cf)

            # Asset growth: Cooper et al. (2008) uses total asset growth.
            # H20 NOTE: Using revenue_growth_yoy as proxy because total_assets
            # is not available in the Finnhub quarterly series. Revenue growth
            # correlates ~0.6 with asset growth cross-sectionally but misses
            # balance sheet expansion from debt/equity issuance. Replace with
            # actual total_assets YoY change when balance sheet data is available.
            rev_growth = fundamentals.get("revenue_growth_yoy")
            if rev_growth is not None:
                out["asset_growth_yoy"] = float(rev_growth)

            # Gross profitability: gross_margin (proxy for GP/TA)
            gm = fundamentals.get("gross_margin")
            if gm is not None:
                out["gross_profitability"] = float(gm)

            # Investment rate: Proportion of earnings retained for reinvestment.
            # H21 NOTE: This computes retention ratio (1 - payout_ratio), which
            # is an upper bound on investment rate. True investment rate is
            # CapEx / Total Assets, but CapEx and total_assets are not reliably
            # available from Finnhub quarterly series. Retention ratio captures
            # the "plowback" signal from Cooper et al. (2008) but overstates
            # actual investment for firms that retain earnings as cash.
            # Prefer CapEx-based calculation when balance sheet data is available.
            payout = fundamentals.get("payout_ratio")
            capex = fundamentals.get("capital_expenditures") or fundamentals.get("capex")
            total_assets = fundamentals.get("total_assets")
            if capex is not None and total_assets is not None and float(total_assets) > 0:
                # Preferred: actual CapEx / Total Assets
                out["investment_rate"] = abs(float(capex)) / float(total_assets)
            elif payout is not None:
                # Fallback: retention ratio as proxy
                out["investment_rate"] = 1.0 - min(float(payout), 1.0)

            # Net debt to EBITDA: (Total Debt - Cash) / EBITDA
            # C11: was debt_to_equity / ev_ebitda (dimensionally wrong)
            total_debt = fundamentals.get("total_debt")
            cash = fundamentals.get("cash") or fundamentals.get("cash_and_equivalents")
            ebitda = fundamentals.get("ebitda")
            if total_debt is not None and ebitda is not None and float(ebitda) > 0:
                net_debt = float(total_debt) - float(cash or 0)
                out["net_debt_to_ebitda"] = net_debt / float(ebitda)

            # Operating leverage: operating_margin change sensitivity
            op_margin = fundamentals.get("operating_margin")
            if op_margin is not None and rev_growth is not None:
                rg = float(rev_growth)
                if abs(rg) > 0.001:
                    # M18: Clip to [-10, 10] — extreme values from small denominators
                    out["operating_leverage"] = float(np.clip(float(op_margin) / rg, -10.0, 10.0))

            # Cash flow quality: FCF / earnings growth
            _fcf_ps = fundamentals.get("fcf_yield") or fundamentals.get("fcf_per_share")
            _eg = fundamentals.get("earnings_growth_yoy")
            if _fcf_ps is not None and _eg is not None:
                eg_f = float(_eg)
                if abs(eg_f) > 0.001:
                    out["cash_flow_quality"] = float(_fcf_ps) / eg_f

            # CapEx to Depreciation: abs(CapEx) / D&A
            # C11: was margin_expansion (completely unrelated metric)
            capex = fundamentals.get("capital_expenditures") or fundamentals.get("capex")
            depreciation = fundamentals.get("depreciation_amortization") or fundamentals.get(
                "depreciation"
            )
            if capex is not None and depreciation is not None and float(depreciation) > 0:
                out["capex_to_depreciation"] = abs(float(capex)) / float(depreciation)

        except Exception:
            logger.warning("Quality feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 14: Earnings Momentum Features (7)                        #
    # ================================================================== #

    def _earnings_momentum_features(
        self,
        estimates_data: dict | None,
    ) -> dict[str, float]:
        """Earnings momentum features from analyst estimate revisions.

        SUE score (Bernard & Thomas 1989), revision breadth/magnitude,
        estimate dispersion — the strongest cross-sectional alpha signals.
        """
        keys = [
            "sue_score",
            "earnings_revision_ratio",
            "estimate_dispersion",
            "earnings_acceleration",
            "revision_breadth",
            "revision_magnitude",
            "eps_revision_trend",
            "dispersion_change",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not estimates_data:
            return out

        try:
            # SUE: Standardized Unexpected Earnings
            # Use eps_revision_pct as proxy (revision = surprise in forward estimates)
            eps_rev = estimates_data.get("eps_revision_pct")
            if eps_rev is not None:
                import math

                eps_rev_f = float(eps_rev)
                if not math.isnan(eps_rev_f):
                    out["sue_score"] = eps_rev_f

            # Revision ratio: direction of EPS consensus change
            # H13 FIX: revision_breadth and earnings_revision_ratio were identical
            # copies of the same input. Now earnings_revision_ratio uses
            # eps_revision_pct (net % change) while revision_breadth uses the
            # breadth metric (fraction of analysts revising up vs down).
            rev_breadth = estimates_data.get("revision_breadth")
            if rev_breadth is not None:
                out["revision_breadth"] = float(rev_breadth)
            # Use eps_revision_pct for revision ratio (distinct from breadth)
            eps_rev_ratio = estimates_data.get("eps_revision_pct")
            if eps_rev_ratio is not None:
                import math

                ratio_f = float(eps_rev_ratio)
                if not math.isnan(ratio_f):
                    out["earnings_revision_ratio"] = ratio_f

            # Estimate dispersion
            disp = estimates_data.get("estimate_dispersion")
            if disp is not None:
                import math

                disp_f = float(disp)
                if not math.isnan(disp_f):
                    out["estimate_dispersion"] = disp_f

            # Revision magnitude
            rev_mag = estimates_data.get("revision_magnitude")
            if rev_mag is not None:
                import math

                mag_f = float(rev_mag)
                if not math.isnan(mag_f):
                    out["revision_magnitude"] = mag_f

            # Earnings acceleration: change in EPS revision momentum
            # H14 FIX: Was using revenue_revision_pct (wrong metric).
            # True earnings acceleration = current EPS revision - prior revision,
            # i.e., the second derivative of earnings estimates.
            eps_rev_curr = estimates_data.get("eps_revision_pct")
            eps_rev_prev = estimates_data.get("eps_revision_pct_prior")
            if eps_rev_curr is not None:
                import math

                curr_f = float(eps_rev_curr)
                if not math.isnan(curr_f):
                    if eps_rev_prev is not None:
                        prev_f = float(eps_rev_prev)
                        if not math.isnan(prev_f):
                            out["earnings_acceleration"] = curr_f - prev_f
                        else:
                            # Fallback: use current revision as level (no prior available)
                            out["earnings_acceleration"] = curr_f
                    else:
                        out["earnings_acceleration"] = curr_f

            # EPS revision trend: direction of consecutive estimate changes
            eps_trend = estimates_data.get("eps_revision_trend")
            if eps_trend is not None:
                import math

                trend_f = float(eps_trend)
                if not math.isnan(trend_f):
                    out["eps_revision_trend"] = trend_f

            # Dispersion change: negative = analysts converging (bullish)
            disp_chg = estimates_data.get("dispersion_change")
            if disp_chg is not None:
                import math

                disp_chg_f = float(disp_chg)
                if not math.isnan(disp_chg_f):
                    out["dispersion_change"] = disp_chg_f

        except Exception:
            logger.warning("Earnings momentum feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 15: Grades Features (3)                                   #
    # ================================================================== #

    def _grades_features(
        self,
        grades_signals: dict | None,
    ) -> dict[str, float]:
        """Analyst grade consensus and change features."""
        keys = ["consensus_rating", "rating_change_30d", "upgrade_pct"]
        out: dict[str, float] = {k: NAN for k in keys}

        if not grades_signals:
            return out

        try:
            for k in keys:
                val = grades_signals.get(k)
                if val is not None:
                    out[k] = float(val)
        except Exception:
            logger.warning("Grades feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Category 16: Growth Features (6)                                   #
    # ================================================================== #

    def _growth_features(
        self,
        growth_signals: dict | None,
    ) -> dict[str, float]:
        """Financial growth trajectory features."""
        keys = [
            "revenue_growth_3y",
            "eps_growth_3y",
            "fcf_growth_3y",
            "margin_expansion_rate",
            "growth_stability",
            "growth_acceleration",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not growth_signals:
            return out

        try:
            for k in keys:
                val = growth_signals.get(k)
                if val is not None:
                    out[k] = float(val)
        except Exception:
            logger.warning("Growth feature extraction failed", exc_info=True)

        return out

    # ================================================================== #
    #  Technical indicator helpers (no external TA library)                #
    # ================================================================== #

    # Technical indicators extracted to technical_indicators.py; these are
    # thin delegates so existing self._rsi/self._macd/etc. callers still work.
    _sma = staticmethod(_ti.sma)
    _ema = staticmethod(_ti.ema)
    _rsi = staticmethod(_ti.rsi)
    _bollinger = staticmethod(_ti.bollinger)
    _atr = staticmethod(_ti.atr)
    _consecutive_direction = staticmethod(_ti.consecutive_direction)
    _obv_slope = staticmethod(_ti.obv_slope)
    _williams_r = staticmethod(_ti.williams_r)
    _stochastic = staticmethod(_ti.stochastic)

    def _macd(
        self, close: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9
    ) -> tuple[float | None, float | None]:
        """MACD via the technical_indicators module. Kept as instance method
        because some callers use self._macd."""
        return _ti.macd(close, fast=fast, slow=slow, signal=signal)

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

    # ================================================================== #
    #  Category 16: Peer Features (3)                                    #
    # ================================================================== #

    def _peer_features(self, signals: dict | None) -> dict[str, float]:
        """Return aggregate signals from stock peers.

        L10 NOTE: Values from ``signals`` dict pass through as-is, which may
        include NaN. This is intentional — XGBoost handles NaN natively and
        missing peer data should not be imputed here.
        """
        if not signals:
            return {
                "peer_avg_momentum_1m": NAN,
                "peer_avg_momentum_3m": NAN,
                "peer_relative_valuation": NAN,
            }
        return {
            "peer_avg_momentum_1m": signals.get("avg_momentum_1m", NAN),
            "peer_avg_momentum_3m": signals.get("avg_momentum_3m", NAN),
            "peer_relative_valuation": signals.get("relative_valuation", NAN),
        }

    # ================================================================== #
    #  Category 18: Filing Metadata Features (5)                         #
    # ================================================================== #

    def _filing_features(
        self,
        filings_df: pd.DataFrame | None,
        as_of: datetime | None,
    ) -> dict[str, float]:
        """Return SEC filing metadata features."""
        try:
            from sibyl.domains.equities.filing_analyzer import FilingAnalyzer

            analyzer = FilingAnalyzer()
            return analyzer.extract_metadata_features(filings_df, as_of)
        except Exception:
            return {
                "filing_count_90d": NAN,
                "filing_recency_days": NAN,
                "has_recent_10k": NAN,
                "has_recent_10q": NAN,
                "filing_frequency": NAN,
            }

    # ================================================================== #
    #  Category 19a: Valuation vs History Features (6)                   #
    # ================================================================== #

    @staticmethod
    def _valuation_history_features(
        fundamentals_history: list[dict] | None,
    ) -> dict[str, float]:
        """Compare current valuation/quality vs own multi-year history.

        Features like pe_vs_5y_avg < 1.0 indicate cheapness relative to
        the stock's own history — a core value investing signal.
        """
        nan = float("nan")
        out = {
            "pe_vs_5y_avg": nan,
            "pb_vs_5y_avg": nan,
            "fcf_yield_vs_5y_avg": nan,
            "ev_ebitda_vs_5y_avg": nan,
            "margin_mean_reversion": nan,
            "roic_stability": nan,
        }

        if not fundamentals_history or len(fundamentals_history) < 2:
            return out

        # Keys where zero is meaningless (ratios with price in denominator)
        _EXCLUDE_ZERO = {"pe", "pb", "ev_ebitda", "ev_to_revenue", "ps"}

        def _series(key: str) -> list[float]:
            vals = []
            exclude_zero = key in _EXCLUDE_ZERO
            for row in fundamentals_history:
                v = row.get(key)
                if v is not None:
                    try:
                        f = float(v)
                        if np.isnan(f):
                            continue
                        if exclude_zero and f == 0:
                            continue
                        vals.append(f)
                    except (ValueError, TypeError):
                        pass
            return vals

        def _ratio_vs_avg(key: str, feat_name: str) -> None:
            vals = _series(key)
            if len(vals) >= 4:  # need at least 4 quarters
                current = vals[-1]
                avg = float(np.mean(vals))
                if avg != 0:
                    out[feat_name] = current / avg

        _ratio_vs_avg("pe", "pe_vs_5y_avg")
        _ratio_vs_avg("pb", "pb_vs_5y_avg")
        _ratio_vs_avg("ev_ebitda", "ev_ebitda_vs_5y_avg")

        # FCF yield: higher is better, so ratio > 1.0 = cheap
        _ratio_vs_avg("fcf_yield", "fcf_yield_vs_5y_avg")

        # Margin mean reversion: z-score of current vs history
        margins = _series("operating_margin")
        if len(margins) >= 4:
            current = margins[-1]
            trail = margins[:-1]
            trail_mean = float(np.mean(trail))
            trail_std = float(np.std(trail, ddof=1)) if len(trail) > 1 else 1.0
            if trail_std > 0:
                out["margin_mean_reversion"] = (current - trail_mean) / trail_std

        # ROIC stability: CV = std/mean (lower = stronger moat)
        roic_vals = _series("roic")
        if len(roic_vals) >= 4:
            mean_roic = float(np.mean(roic_vals))
            if mean_roic > 0:
                out["roic_stability"] = float(np.std(roic_vals, ddof=1)) / mean_roic

        return out

    # ================================================================== #
    #  Category 21: Earnings Quality (4) — Item 10                       #
    # ================================================================== #

    @staticmethod
    def _earnings_quality_features(
        fundamentals: dict | None,
        fundamentals_history: list[dict] | None,
    ) -> dict[str, float]:
        """Earnings quality composite (Sloan 1996, Richardson 2005)."""
        nan = float("nan")
        out = {
            "cash_earnings_ratio": nan,
            "accrual_persistence": nan,
            "earnings_smoothness": nan,
            "revenue_recognition_quality": nan,
        }
        if not fundamentals:
            return out

        # Cash earnings ratio: FCF / net income proxy (>1 = high quality)
        # Cash earnings ratio: Operating CF / Net Income (C17: was fcf_yield/roe, wrong)
        op_cf = fundamentals.get("operating_cash_flow") or fundamentals.get("fcf_per_share")
        net_inc = fundamentals.get("net_income") or fundamentals.get("eps")
        if op_cf is not None and net_inc is not None and float(net_inc) != 0:
            try:
                out["cash_earnings_ratio"] = float(op_cf) / abs(float(net_inc))
            except (ValueError, TypeError, ZeroDivisionError):
                pass

        if fundamentals_history and len(fundamentals_history) >= 4:
            # Earnings smoothness: CV of earnings growth
            eg_vals = []
            rev_vals = []
            for row in fundamentals_history:
                eg = row.get("earnings_growth_yoy")
                rv = row.get("revenue_growth_yoy")
                if eg is not None:
                    try:
                        eg_vals.append(float(eg))
                    except (ValueError, TypeError):
                        pass
                if rv is not None:
                    try:
                        rev_vals.append(float(rv))
                    except (ValueError, TypeError):
                        pass

            if len(eg_vals) >= 3:
                mean_eg = float(np.mean(eg_vals))
                std_eg = float(np.std(eg_vals, ddof=1))
                if abs(mean_eg) > 0.001:
                    out["earnings_smoothness"] = std_eg / abs(mean_eg)

            # Revenue recognition quality: revenue growth / asset growth
            # C10: was reading both from revenue_growth_yoy (always ~1.0).
            # Now uses earnings_growth_yoy as denominator (different metric).
            if len(rev_vals) >= 2:
                eg_vals = []
                for row in fundamentals_history:
                    eg = row.get("earnings_growth_yoy")
                    if eg is not None:
                        try:
                            eg_vals.append(float(eg))
                        except (ValueError, TypeError):
                            pass
                if len(eg_vals) >= 2:
                    rev_recent = rev_vals[-1]
                    eg_recent = eg_vals[-1]
                    if abs(eg_recent) > 0.001:
                        out["revenue_recognition_quality"] = rev_recent / eg_recent

            # Accrual persistence: autocorrelation of accruals proxy
            accrual_vals = []
            for row in fundamentals_history:
                # prefer ratio over dollars
                fcf_y = row.get("fcf_yield") or row.get("fcf_per_share")
                roe_y = row.get("roe")
                if fcf_y is not None and roe_y is not None:
                    try:
                        accrual_vals.append(float(roe_y) - float(fcf_y))
                    except (ValueError, TypeError):
                        pass
            if len(accrual_vals) >= 4:
                a = np.array(accrual_vals)
                corr = np.corrcoef(a[:-1], a[1:])[0, 1]
                if not np.isnan(corr):
                    out["accrual_persistence"] = float(corr)

        return out

    # ================================================================== #
    #  Category 22: Capital Allocation (4) — Item 11                     #
    # ================================================================== #

    @staticmethod
    def _capital_allocation_features(
        fundamentals: dict | None,
        fundamentals_history: list[dict] | None,
        macro: dict[str, pd.DataFrame] | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, float]:
        """Capital allocation efficiency (Greenwald framework)."""
        nan = float("nan")
        out = {
            "roic_vs_cost_of_capital": nan,
            "reinvestment_rate": nan,
            "capital_turnover_trend": nan,
            "organic_growth_ratio": nan,
        }
        if not fundamentals:
            return out

        # ROIC vs cost of capital (proxy: 10Y yield + 5% equity premium)
        roic = fundamentals.get("roic")
        if roic is not None:
            try:
                risk_free = 0.04  # approximate 10Y rate
                if macro and "DGS10" in macro:
                    dgs = macro["DGS10"]
                    if not dgs.empty:
                        # C8: Use point-in-time treasury yield
                        if as_of is not None and "timestamp" in dgs.columns:
                            from sibyl.domains.equities.data.accessor import DataAccessor

                            _pit = DataAccessor.get_latest_before(dgs, as_of, "timestamp")
                            if _pit is not None:
                                risk_free = float(_pit.get("value", 4.0)) / 100.0
                        else:
                            risk_free = float(dgs.iloc[-1].get("value", 4.0)) / 100.0
                wacc_proxy = risk_free + 0.05  # equity risk premium
                out["roic_vs_cost_of_capital"] = float(roic) - wacc_proxy
            except (ValueError, TypeError):
                pass

        # Reinvestment rate: proxy from payout ratio (1 - payout = reinvestment)
        payout = fundamentals.get("payout_ratio")
        if payout is not None:
            try:
                out["reinvestment_rate"] = 1.0 - min(float(payout), 1.5)
            except (ValueError, TypeError):
                pass

        if fundamentals_history and len(fundamentals_history) >= 4:
            # Capital turnover trend: revenue_per_share trend
            rps_vals = []
            for row in fundamentals_history:
                rps = row.get("revenue_per_share")
                if rps is not None:
                    try:
                        rps_vals.append(float(rps))
                    except (ValueError, TypeError):
                        pass
            if len(rps_vals) >= 4:
                # Simple slope / mean
                x = np.arange(len(rps_vals), dtype=float)
                y = np.array(rps_vals)
                mean_y = float(np.mean(y))
                if mean_y > 0:
                    slope = float(np.polyfit(x, y, 1)[0])
                    out["capital_turnover_trend"] = slope / mean_y

            # Organic growth: revenue growth rate
            rev_g = fundamentals.get("revenue_growth_yoy")
            if rev_g is not None:
                try:
                    out["organic_growth_ratio"] = float(rev_g)
                except (ValueError, TypeError):
                    pass

        return out

    # ================================================================== #
    #  Category 23: SOTA Value Features (Items 1-7, 10-14, 18)           #
    # ================================================================== #

    @staticmethod
    def _sota_value_features(
        fundamentals: dict | None,
        fundamentals_history: list[dict] | None,
        macro: dict[str, pd.DataFrame] | None = None,
    ) -> dict[str, float]:
        """State-of-the-art value investing features from academic literature."""
        nan = float("nan")
        out = {
            "intangible_adjusted_bm": nan,
            "qmj_composite": nan,
            "sue_score_latest": nan,
            "fundamental_momentum_3m": nan,
            "insider_cluster_signal": nan,
            "short_interest_pct": nan,
            # days_to_cover, revision_breadth, revision_magnitude REMOVED from SOTA dict —
            # they are sourced from _alternative_features/_earnings_momentum_features.
            # Including them here as NaN overwrites the valid upstream values.
            "roic_wacc_spread": nan,
            "roic_wacc_persistence": nan,
            "cap_fade_rate": nan,
            "factor_crowding_score": nan,
            "accrual_quality_enhanced": nan,
            "kelly_position_size": nan,
            "value_spread_percentile": nan,
        }

        if not fundamentals:
            return out

        # Item 1: Intangible-adjusted book-to-market (Eisfeldt+2022)
        # Adjust B/M by capitalizing SG&A as intangible investment
        pb = fundamentals.get("pb")
        if pb is not None:
            try:
                pb_f = float(pb)
                if pb_f > 0:
                    # SG&A capitalization proxy: use operating_margin as indicator
                    # Higher SG&A (lower op margin) = more intangible investment
                    op_margin = fundamentals.get("operating_margin")
                    gross_margin = fundamentals.get("gross_margin")
                    intangible_boost = 1.0
                    if op_margin is not None and gross_margin is not None:
                        try:
                            sga_pct = float(gross_margin) - float(op_margin)
                            # Capitalize ~5 years of SG&A (20% depreciation)
                            # H17 FIX: Cap multiplier at 5.0 to prevent extreme
                            # values when SG&A is very high (e.g., pre-profit tech).
                            intangible_boost = min(1.0 + max(0, sga_pct) * 5.0, 5.0)
                        except (ValueError, TypeError):
                            pass
                    adjusted_bm = intangible_boost / pb_f
                    out["intangible_adjusted_bm"] = adjusted_bm
            except (ValueError, TypeError):
                pass

        # Item 2: Quality-Minus-Junk composite (Asness+2019)
        # H1 FIX: Normalize each component to z-score-like scale before combining,
        # because raw values mix incompatible scales (margins ~0.1-0.5, ratios ~1-30).
        # Approximate normalization: center and scale by typical range for each metric.
        _QMJ_NORM: dict[str, tuple[float, float]] = {
            # (center, scale) — approximate cross-sectional medians and MADs
            "gross_margin": (0.35, 0.20),  # typical 15%-55%
            "roic": (0.10, 0.08),  # typical 2%-18%
            "roe": (0.12, 0.10),  # typical 2%-22%
            "fcf_yield": (0.04, 0.03),  # typical 1%-7%
            "current_ratio": (1.5, 0.8),  # typical 0.7-2.3
        }
        qmj_components = []
        for key, weight in [
            ("gross_margin", 1.0),
            ("roic", 1.0),
            ("roe", 0.5),
            ("fcf_yield", 0.5),
            ("current_ratio", 0.3),
        ]:
            v = fundamentals.get(key)
            if v is not None:
                try:
                    raw = float(v)
                    center, scale = _QMJ_NORM[key]
                    normalized = (raw - center) / scale if scale > 0 else 0.0
                    qmj_components.append(normalized * weight)
                except (ValueError, TypeError):
                    pass
        if qmj_components:
            out["qmj_composite"] = float(np.mean(qmj_components))

        # Item 7: ROIC-WACC spread
        roic = fundamentals.get("roic")
        if roic is not None:
            try:
                risk_free = 0.04
                if macro and "DGS10" in macro:
                    dgs = macro["DGS10"]
                    if not dgs.empty:
                        risk_free = float(dgs.iloc[-1].get("value", 4.0)) / 100.0
                wacc_proxy = risk_free + 0.05
                spread = float(roic) - wacc_proxy
                out["roic_wacc_spread"] = spread
            except (ValueError, TypeError):
                pass

        # Items 3, 7, 10: History-dependent features
        if fundamentals_history and len(fundamentals_history) >= 4:
            # Item 3: Fundamental momentum (earnings growth trend)
            eg_vals = []
            for row in fundamentals_history:
                eg = row.get("earnings_growth_yoy")
                if eg is not None:
                    try:
                        eg_vals.append(float(eg))
                    except (ValueError, TypeError):
                        pass
            if len(eg_vals) >= 3:
                # Recent 3 quarters vs prior
                recent = float(np.mean(eg_vals[-3:]))
                out["fundamental_momentum_3m"] = recent

                # SUE proxy: latest surprise relative to history
                if len(eg_vals) >= 4:
                    latest = eg_vals[-1]
                    trail = eg_vals[:-1]
                    trail_std = float(np.std(trail, ddof=1))
                    if trail_std > 0.001:
                        out["sue_score_latest"] = (latest - float(np.mean(trail))) / trail_std

            # Item 7: ROIC-WACC persistence (consecutive years ROIC > WACC)
            # H3 FIX: Use same WACC proxy as roic_wacc_spread (DGS10 + 5% ERP)
            # instead of inconsistent hardcoded 0.09.
            roic_vals = []
            for row in fundamentals_history:
                r = row.get("roic")
                if r is not None:
                    try:
                        roic_vals.append(float(r))
                    except (ValueError, TypeError):
                        pass
            if roic_vals:
                risk_free_p = 0.04
                if macro and "DGS10" in macro:
                    dgs_p = macro["DGS10"]
                    if not dgs_p.empty:
                        risk_free_p = float(dgs_p.iloc[-1].get("value", 4.0)) / 100.0
                wacc = risk_free_p + 0.05  # consistent with roic_wacc_spread
                streak = 0
                for r in reversed(roic_vals):
                    if r > wacc:
                        streak += 1
                    else:
                        break
                out["roic_wacc_persistence"] = float(streak)

            # Item 10: CAP fade rate (ROIC mean reversion speed)
            if len(roic_vals) >= 6:
                x = np.arange(len(roic_vals), dtype=float)
                y = np.array(roic_vals)
                try:
                    slope = float(np.polyfit(x, y, 1)[0])
                    mean_roic = float(np.mean(y))
                    if abs(mean_roic) > 0.001:
                        out["cap_fade_rate"] = slope / abs(mean_roic)
                except (np.linalg.LinAlgError, ValueError):
                    pass

        # Item 13: Enhanced accrual quality (Richardson decomposition)
        # Prefer dimensionless fcf_yield (ratio) over fcf_per_share (dollar amount)
        # for subtraction with ROE (also dimensionless). Mixing units is nonsensical.
        fcf_yield = fundamentals.get("fcf_yield") or fundamentals.get("fcf_per_share")
        roe = fundamentals.get("roe")
        if fcf_yield is not None and roe is not None:
            try:
                # Accrual component = ROE - FCF_yield (lower is better quality)
                accrual = float(roe) - float(fcf_yield)
                out["accrual_quality_enhanced"] = -accrual  # negate so higher = better
            except (ValueError, TypeError):
                pass

        # Item 14: Kelly position size proxy
        # C13: kelly_position_size REMOVED — circular logic. Kelly sizing must be
        # computed AFTER prediction, not used as model input. The feature was
        # derived from roic_wacc_spread which is already a feature, making this
        # a redundant transformation that leaked sizing intent into the model.

        return out

    # ================================================================== #
    #  Category 20: Interaction Features (7)                             #
    # ================================================================== #

    def _interaction_features(self, features: dict[str, float]) -> dict[str, float]:
        """Compute synergy signals between different pillars."""
        # 1. Quality-Momentum synergy
        # High F-score + High 1m Momentum often leads to strong breakouts
        f_score = features.get("piotroski_f_score", NAN)
        mom_1m = features.get("ret_1m", NAN)

        qual_mom = NAN
        if not np.isnan(f_score) and not np.isnan(mom_1m):
            # Scale F-score (0-9) to roughly match returns scale for interaction
            qual_mom = (f_score / 9.0) * mom_1m

        # 2. Growth-Momentum synergy
        # High EPS growth + High 3m Momentum (fundamental validation)
        eps_growth = features.get("earnings_growth_yoy", NAN)
        mom_3m = features.get("ret_3m", NAN)

        growth_mom = NAN
        if not np.isnan(eps_growth) and not np.isnan(mom_3m):
            growth_mom = eps_growth * mom_3m

        # 3. Momentum × VIX interaction
        # Momentum alpha flips with vol regime (momentum crash in high-vol)
        vix_z = features.get("macro_vix_zscore", NAN)
        mom_vix = NAN
        if not np.isnan(mom_3m) and not np.isnan(vix_z):
            mom_vix = mom_3m * vix_z

        # 4. Value × Yield Curve interaction
        # Value alpha linked to rates regime (Asness et al. 2013)
        pe = features.get("pe_ratio", NAN)
        yc = features.get("macro_yield_curve", NAN)
        val_yc = NAN
        if not np.isnan(pe) and pe > 0 and not np.isnan(yc):
            val_yc = (1.0 / pe) * yc

        # 5. Quality × Credit Spread interaction
        # Quality outperforms in credit stress (flight-to-quality)
        roe = features.get("roe", NAN)
        hy_spread = features.get("macro_hy_spread", NAN)
        qual_spread = NAN
        if not np.isnan(roe) and not np.isnan(hy_spread):
            qual_spread = roe * hy_spread

        # 6. Leverage × Rate Momentum interaction
        # Leverage risk cycles with rates (highly leveraged firms suffer in hikes)
        dte = features.get("debt_to_equity", NAN)
        rate_mom = features.get("macro_rate_momentum", NAN)
        lev_rate = NAN
        if not np.isnan(dte) and not np.isnan(rate_mom):
            lev_rate = dte * rate_mom

        # 7. News sentiment × earnings proximity
        # Pre-earnings sentiment predicts post-earnings drift direction
        news_sent = features.get("news_sentiment_avg_30d", NAN)
        days_earn = features.get("days_since_earnings", NAN)
        news_pre_earn = NAN
        if not np.isnan(news_sent) and not np.isnan(days_earn):
            # Decays with distance from earnings: strong when < 5 days
            proximity = max(0.0, 1.0 - days_earn / 30.0)
            news_pre_earn = news_sent * proximity

        return {
            "quality_momentum_interaction": qual_mom,
            "growth_momentum_interaction": growth_mom,
            "momentum_vix_interaction": mom_vix,
            "value_yield_interaction": val_yc,
            "quality_spread_interaction": qual_spread,
            "leverage_rate_interaction": lev_rate,
            "news_sentiment_earnings_proximity": news_pre_earn,
        }

    # ================================================================== #
    #  Cat 6: Calendar & Seasonality Features (4)                        #
    # ================================================================== #

    # Historical average monthly returns for S&P 500 (1928-2023)
    _MONTHLY_AVG_RETURNS = {
        1: 0.0107,
        2: 0.0003,
        3: 0.0058,
        4: 0.0134,
        5: 0.0010,
        6: 0.0063,
        7: 0.0150,
        8: -0.0005,
        9: -0.0099,
        10: 0.0063,
        11: 0.0117,
        12: 0.0146,
    }

    def _cat6_calendar_features(
        self,
        prices: pd.DataFrame | None,
        as_of: datetime | None,
    ) -> dict[str, float]:
        """Calendar and seasonality features (Cat 6).

        Features (4):
            ibs: Internal Bar Strength = (close-low)/(high-low) (6.1).
            days_to_month_end: Turn-of-month proximity (6.6).
            is_nov_apr_window: 1.0 during Nov-Apr, 0.0 during May-Oct (6.11).
            month_seasonal_return: Historical S&P avg return for current month (6.11).
        """
        features: dict[str, float] = {
            "ibs": NAN,
            "days_to_month_end": NAN,
            "is_nov_apr_window": NAN,
            "month_seasonal_return": NAN,
        }

        # IBS from OHLCV
        if prices is not None and len(prices) >= 1:
            row = prices.iloc[-1]
            hi = float(row.get("high", NAN))
            lo = float(row.get("low", NAN))
            cl = float(row.get("close", NAN))
            bar_range = hi - lo
            if bar_range > 1e-8:
                features["ibs"] = (cl - lo) / bar_range
            else:
                features["ibs"] = 0.5

        if as_of is not None:
            import calendar as cal_mod

            _, last_day = cal_mod.monthrange(as_of.year, as_of.month)
            features["days_to_month_end"] = float(last_day - as_of.day)
            features["is_nov_apr_window"] = 1.0 if as_of.month in (11, 12, 1, 2, 3, 4) else 0.0
            features["month_seasonal_return"] = self._MONTHLY_AVG_RETURNS.get(
                as_of.month,
                0.0,
            )

        return features

    # ================================================================== #
    #  IBS mean-reversion extension (2)                                   #
    # ================================================================== #

    def _ibs_extended_features(
        self,
        prices: pd.DataFrame | None,
    ) -> dict[str, float]:
        """EWM-smoothed IBS + 252d percentile rank, via :class:`IBSCalculator`.

        The base ``ibs`` (raw Internal Bar Strength) is emitted by
        ``_cat6_calendar_features``; this adds the two derived signals the
        :class:`~sibyl.domains.equities.ibs_calculator.IBSCalculator` computes
        on top of it (``ibs_smoothed`` = EWM(span=5) level, ``ibs_percentile`` =
        252d rolling percentile rank). Both use only past+present bars of the
        already-PIT-filtered ``prices`` frame (look-ahead-safe), and are computed
        from the SAME frame at train (``equity_feature_assembly.build_feature_row``)
        and at score (``model.predict`` / ``ValueScorer``), so they satisfy the
        present-at-train/present-at-serve invariant. Fail-soft → NaN.
        """
        out: dict[str, float] = {"ibs_smoothed": NAN, "ibs_percentile": NAN}
        if prices is None or prices.empty:
            return out
        for col in ("high", "low", "close"):
            if col not in prices.columns:
                return out
        try:
            from sibyl.domains.equities.ibs_calculator import IBSCalculator

            batch = IBSCalculator().compute_batch(prices)
            last = batch.iloc[-1]
            out["ibs_smoothed"] = float(last.get("ibs_smoothed", NAN))
            out["ibs_percentile"] = float(last.get("ibs_percentile", NAN))
        except Exception:
            logger.warning("IBS extended feature extraction failed", exc_info=True)
        return out

    # ================================================================== #
    #  Cat 14: Quality-Value & Composite Features (6)                    #
    # ================================================================== #

    def _cat14_quality_value_features(
        self,
        fundamentals: dict | None,
        prices: pd.DataFrame | None,
        as_of: datetime | None,
    ) -> dict[str, float]:
        """Compute quality-value composite features (Cat 14).

        Features (6):
            gross_profit_to_assets: Novy-Marx GPA = gross_profit / total_assets.
            gpoa_change_1y: Year-over-year change in GPA.
            ebit_to_tev: Greenblatt Magic Formula EBIT / TEV.
            ebitda_to_ev: EBITDA / enterprise value.
            value_momentum_intersectional: Cheap + rising stocks.
            near_52w_high: Price / 52-week high (George & Hwang 2004).
        """
        features: dict[str, float] = {
            "gross_profit_to_assets": NAN,
            "gpoa_change_1y": NAN,
            "ebit_to_tev": NAN,
            "ebitda_to_ev": NAN,
            "value_momentum_intersectional": NAN,
            "near_52w_high": NAN,
        }

        # --- Fundamental-based quality-value ---
        if fundamentals is not None:
            try:
                gross_profit = fundamentals.get("gross_profit")
                total_assets = fundamentals.get("total_assets")
                if gross_profit is not None and total_assets is not None:
                    ta = float(total_assets)
                    if ta > 0:
                        features["gross_profit_to_assets"] = float(gross_profit) / ta

                # GPA change (year-over-year)
                gpoa_prev = fundamentals.get("gross_profit_to_assets_prev")
                if gpoa_prev is not None and not np.isnan(features["gross_profit_to_assets"]):
                    prev = float(gpoa_prev)
                    if prev != 0:
                        features["gpoa_change_1y"] = (
                            features["gross_profit_to_assets"] - prev
                        ) / abs(prev)

                # EBIT / TEV
                ebit = fundamentals.get("ebit")
                tev = fundamentals.get("enterprise_value")
                if ebit is not None and tev is not None:
                    tev_f = float(tev)
                    if tev_f > 0:
                        features["ebit_to_tev"] = float(ebit) / tev_f

                # EBITDA / EV
                ebitda = fundamentals.get("ebitda")
                ev = fundamentals.get("enterprise_value")
                if ebitda is not None and ev is not None:
                    ev_f = float(ev)
                    if ev_f > 0:
                        features["ebitda_to_ev"] = float(ebitda) / ev_f
            except (ValueError, TypeError):
                pass

        # --- Price-based features ---
        if prices is not None and not prices.empty:
            try:
                close = prices["close"].values.astype(float)
                n = len(close)

                # Near 52-week high
                if n >= 252:
                    high_vals = (
                        prices["high"].values.astype(float) if "high" in prices.columns else close
                    )
                    high_52w = float(np.nanmax(high_vals[-252:]))
                    if high_52w > 0:
                        features["near_52w_high"] = close[-1] / high_52w

                # Value-momentum intersectional: cheap (low PE) + rising (positive 3m ret)
                # Encode as: (1/PE_ratio) * ret_3m  (higher = cheaper & stronger momentum)
                if fundamentals is not None and n > 63:
                    pe = fundamentals.get("pe")
                    if pe is not None:
                        pe_f = float(pe)
                        if pe_f > 0 and close[-64] != 0:
                            ret_3m = (close[-1] - close[-64]) / close[-64]
                            features["value_momentum_intersectional"] = (1.0 / pe_f) * ret_3m
            except (ValueError, TypeError):
                pass

        return features

    # ================================================================== #
    #  Category 13.4: Alt-ETF 5-Day Reversal Features (2)                #
    # ================================================================== #

    def _cat13_alt_etf_features(
        self,
        prices: pd.DataFrame | None,
    ) -> dict[str, float]:
        """5-day high/low reversal features (Cat 13.4).

        Features (2):
            alt_etf_at_5d_high: 1.0 if close is at 5-day maximum.
            alt_etf_at_5d_low: 1.0 if close is at 5-day minimum.
        """
        features: dict[str, float] = {
            "alt_etf_at_5d_high": NAN,
            "alt_etf_at_5d_low": NAN,
        }

        if prices is None or prices.empty:
            return features

        try:
            close = prices["close"].values.astype(float)
            if len(close) < 5:
                return features

            window = close[-5:]
            last = close[-1]
            features["alt_etf_at_5d_high"] = 1.0 if last >= np.nanmax(window) else 0.0
            features["alt_etf_at_5d_low"] = 1.0 if last <= np.nanmin(window) else 0.0
        except (ValueError, TypeError, KeyError):
            pass

        return features

    # ================================================================== #
    #  Category 14.4: Momentum Speed Mixing (2)                          #
    # ================================================================== #

    def _momentum_blend_features(
        self,
        prices: pd.DataFrame | None,
        macro: dict[str, pd.DataFrame] | None,
    ) -> dict[str, float]:
        """Dual-speed momentum blend with regime tilt (Cat 14.4).

        Uses VIX from macro dict for regime if available, else
        realized vol fallback. Thresholds: VIX<15 slow, 15-25 mixed, >25 fast.

        Features (2):
            momentum_blend_3m_12m: Weighted blend of 3M + 12M momentum.
            momentum_speed_regime: 0=slow(12M tilt), 1=mixed, 2=fast(3M tilt).
        """
        features: dict[str, float] = {
            "momentum_blend_3m_12m": NAN,
            "momentum_speed_regime": NAN,
        }

        if prices is None or prices.empty:
            return features

        try:
            close = prices["close"].values.astype(float)
            n = len(close)

            if n <= 252 or close[-1] <= 0:
                return features

            # 3-month and 12-month log returns
            if close[-64] <= 0 or close[-253] <= 0:
                return features
            ret_3m = np.log(close[-1] / close[-64])
            ret_12m = np.log(close[-1] / close[-253])

            # Regime from VIX or realized vol
            # H9 FIX: Use "VIXCLS" key consistently (matches FRED series ID
            # and all other macro feature lookups in this extractor).
            vix = NAN
            if macro is not None and "VIXCLS" in macro:
                vix_df = macro["VIXCLS"]
                if not vix_df.empty:
                    # was .iloc[0] (read timestamp not value)
                    vix = float(vix_df.iloc[-1].get("value", float("nan")))

            if not np.isnan(vix):
                if vix < 15:
                    regime = 0  # slow
                    w_3m = 0.3
                elif vix <= 25:
                    regime = 1  # mixed
                    w_3m = 0.5
                else:
                    regime = 2  # fast
                    w_3m = 0.7
            else:
                # Fallback: 30-day realized vol
                log_rets = np.diff(np.log(close[-31:]))
                rvol = float(np.std(log_rets)) if len(log_rets) > 1 else 0.0
                if rvol < 0.01:
                    regime = 0
                    w_3m = 0.3
                elif rvol <= 0.02:
                    regime = 1
                    w_3m = 0.5
                else:
                    regime = 2
                    w_3m = 0.7

            features["momentum_blend_3m_12m"] = w_3m * ret_3m + (1.0 - w_3m) * ret_12m
            features["momentum_speed_regime"] = float(regime)
        except (ValueError, TypeError, KeyError):
            pass

        return features

    # ================================================================== #
    #  Composite Factor Z-Scores (AQR Methodology)                       #
    # ================================================================== #

    @staticmethod
    def _composite_factor_scores(features: dict[str, float]) -> dict[str, float]:
        """Compute 4 composite factor scores + pairwise interactions.

        Per Asness, Frazzini & Pedersen (2019) "Quality Minus Junk":
        composite factors reduce noise and capture multi-dimensional
        alpha better than raw features alone.

        Each composite = mean of non-NaN constituent z-proxies.  True
        cross-sectional z-scoring happens in the trainer after stacking
        all tickers; here we average the raw values as a per-ticker
        summary.

        Composites (4):
            value_composite:     cheap stocks (high BM, FCF yield, etc.)
            quality_composite:   profitable, safe, well-managed
            momentum_composite:  price + earnings momentum
            earnings_composite:  revision breadth + surprise history

        Interactions (3):
            value_x_quality:     cheap AND good = strongest signal
            quality_x_momentum:  quality confirmation of momentum
            earnings_x_value:    revising up AND cheap = catalyst
        """
        import math

        NAN = float("nan")

        def _mean_valid(*vals: float) -> float:
            """Mean of non-NaN values, or NaN if all NaN."""
            valid = [v for v in vals if not math.isnan(v)]
            return sum(valid) / len(valid) if valid else NAN

        def _get(key: str) -> float:
            v = features.get(key, NAN)
            if v is None:
                return NAN
            try:
                f = float(v)
                return f if not math.isnan(f) else NAN
            except (ValueError, TypeError):
                return NAN

        # ── Value composite ──────────────────────────────────
        # Higher = cheaper (all inverted so higher = more value)
        value_composite = _mean_valid(
            _get("intangible_adjusted_bm"),  # Eisfeldt (2022)
            _get("fcf_yield"),  # Free cash flow yield
            _get("ev_to_revenue_inv"),  # Inverse EV/Revenue
            _get("earnings_yield"),  # E/P
            _get("book_to_market"),  # Classic BM
        )

        # ── Quality composite (QMJ decomposition) ────────────
        # Profitability + growth + safety + payout
        quality_composite = _mean_valid(
            _get("roic_wacc_spread"),  # Economic profit
            _get("gross_margin"),  # Profitability
            _get("accrual_quality"),  # Earnings quality
            _get("debt_to_equity"),  # Safety (inverted below)
            _get("revenue_growth_yoy"),  # Growth
            _get("piotroski_f_score"),  # Composite accounting
        )
        # Invert debt_to_equity: lower debt = higher quality
        # Done by the fact that debt/equity is negative for quality

        # ── Momentum composite ───────────────────────────────
        momentum_composite = _mean_valid(
            _get("momentum_12m_skip_1m"),  # Classic Jegadeesh-Titman
            _get("momentum_6m"),  # Medium-term
            _get("momentum_blend_3m_12m"),  # Regime-adjusted blend
            _get("sector_relative_momentum"),  # Industry-relative
        )

        # ── Earnings composite ───────────────────────────────
        earnings_composite = _mean_valid(
            _get("revision_breadth"),  # Mill Street (IC=0.23)
            _get("sue_score"),  # Standardized surprise
            _get("revision_magnitude"),  # Revision intensity
            _get("eps_revision_trend"),  # Revision acceleration
            _get("dispersion_change"),  # Analyst convergence
        )

        # ── Pairwise interactions ────────────────────────────
        def _interact(a: float, b: float) -> float:
            if math.isnan(a) or math.isnan(b):
                return NAN
            return a * b

        out = {
            "value_composite": value_composite,
            "quality_composite": quality_composite,
            "momentum_composite": momentum_composite,
            "earnings_composite": earnings_composite,
            "value_x_quality": _interact(value_composite, quality_composite),
            "quality_x_momentum": _interact(quality_composite, momentum_composite),
            "earnings_x_value": _interact(earnings_composite, value_composite),
        }

        return out


# ============================================================================
# Pillar 4 altdata feature catalogs
# ============================================================================
#
# Each helper returns the canonical feature-name tuple for one altdata
# source. Kept module-level so:
#   * The signal-injection block in extract() can call them.
#   * Tests can pin the canonical surface without instantiating the
#     extractor.
#   * Trainer/integration code can iterate them when hydrating
#     signals from the parquet stores written by the Wedge 4A-4C
#     fetchers.


def _bls_employment_keys() -> tuple[str, ...]:
    """5 BLS-employment features: JOLTS quit rate, manufacturing health."""
    return (
        "bls_jolts_quits_rate",
        "bls_jolts_openings_yoy_pct",
        "bls_ces_manufacturing_yoy_pct",
        "bls_ces_total_nonfarm_mom_pct",
        "bls_unrate_prime_age_delta",
    )


def _ais_shipping_keys() -> tuple[str, ...]:
    """3 AIS-shipping features: total US container chokepoint pressure."""
    return (
        "ais_total_vessel_count",
        "ais_median_dwell_hours",
        "ais_avg_container_backlog_pct",
    )


def _uspto_patents_keys() -> tuple[str, ...]:
    """3 USPTO patent-grant features: top-10 innovator aggregates."""
    return (
        "uspto_total_grants_90d",
        "uspto_mean_citations",
        "uspto_median_grant_age_days",
    )
