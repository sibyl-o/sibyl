"""Crypto feature extractor for ML model training.

Computes ~160 features from OHLCV + supplementary data for a given point in time.

Feature groups:
    - Momentum (8): returns at 1h, 4h, 1d, 3d, 7d, 14d, 30d, 90d
    - Volatility (6): realized vol at multiple timeframes, vol-of-vol, Parkinson
    - Volume (4): volume ratios, trend, relative volume
    - Contract-specific (4): moneyness, TTE, normalized distance, iv-rv gap
    - Regime (3): RSI, trend strength, drawdown from ATH
    - Calendar (3): hour-of-day, day-of-week, month
    - Microstructure (3): IBS, return skewness, SMA cross (151 Strategies)
    - Derivatives (7): funding rate, 7d avg, OI change 1d/7d, term premium,
                       annualized basis, extreme flag
    - Implied vol (1): live Deribit IV
    - Macro (9): VIX, VIX change, DXY, 10Y yield, yield curve, yield curve spread,
                 Fed balance sheet change, M2 growth rate, HY spread change
    - VRP (3): regime, z-score, momentum of volatility risk premium
    - Event calendar (6): days to FOMC/CPI, FOMC week flag, post-FOMC hours,
                          hours to FOMC, FOMC day flag
    - Cross-asset (2): BTC/ETH spread and its z-score
    - Support/Resistance (2): pivot distance, Donchian position
    - Contrarian (2): contrarian signal, smart money indicator
    - Fear & Greed (2): index level (normalized), 7-day change
    - Options expiry (3): days to Deribit expiry, expiry week flag, IV term
                          structure slope
    - IV skew (3): 25-delta skew proxy, BTC/ETH IV divergence, IV term structure
    - Options/GEX (4): dealer gamma, gamma flip distance, max pain distance,
                       total options OI
    - HMM Regime (3): regime state, bull probability, bear probability
    - Liquidation (2): liquidation risk score, post-liquidation bounce
    - Entropy (3): Shannon entropy of returns, Shannon entropy of volume,
                   Renyi entropy (q=2) of returns — all normalized to [0, 1]
    - Vol surface (5): SVI ATM level, skew, curvature, min-variance moneyness,
                       smile width — from Gatheral SVI fit to options chain
    - Implied bracket priors (3): options-implied bracket probability, implied
                       ladder entropy, implied-vs-market prob gap — from the
                       serve-time FittedVolSurface (S5a)

Usage:
    extractor = CryptoFeatureExtractor(interval="1d")  # daily bars (default)
    extractor = CryptoFeatureExtractor(interval="1h")  # hourly bars
    features = extractor.extract(price_df, metadata, as_of)
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.expiry import time_to_expiry_days
from sibyl.domains.crypto.features.calendar import extract_calendar_features
from sibyl.domains.crypto.features.macro import extract_macro_features
from sibyl.domains.crypto.features.momentum import extract_momentum_features
from sibyl.domains.crypto.features.options_features import (
    extract_iv_skew_features,
    extract_options_vega_theta_features,
)
from sibyl.domains.crypto.features.social import extract_social_features
from sibyl.domains.crypto.features.utils import ensure_ts as _ensure_ts
from sibyl.domains.crypto.features.volatility import extract_volatility_features

logger = logging.getLogger(__name__)

_BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}

# Features injected at prediction time (model.py predict_full), not during
# training-time extraction.  These are the per-method options-implied
# probabilities.  Listed here so feature health checkers and DL expert
# sequence builders can reference them.
PREDICTION_TIME_FEATURES = [
    "options_prob_zscore",
    "options_prob_touch",
    "options_prob_baw",
    "options_prob_vertical",
    "options_prob_disagreement",
    "options_prob_mean",
]


class CryptoFeatureExtractor:
    """Extract features from crypto OHLCV data for ML prediction."""

    def __init__(self, *, interval: str = "1d") -> None:
        """Initialize extractor with bar frequency.

        Args:
            interval: OHLCV bar interval ("1h", "4h", "1d").
                Lookback windows are scaled so that feature semantics remain
                consistent regardless of bar frequency (e.g., ``ret_7d`` always
                represents 7 calendar days of return).
        """
        self._interval = interval
        self._bpd = _BARS_PER_DAY.get(interval, 1)

        from sibyl.domains.crypto.features.liquidity_features import (
            LiquidityFeatureExtractor,
        )

        self._liquidity_extractor = LiquidityFeatureExtractor(interval=interval)

        from sibyl.domains.crypto.features.realized_measures import (
            RealizedMeasuresExtractor,
        )

        self._realized_extractor = RealizedMeasuresExtractor(interval=interval)

        from sibyl.domains.crypto.features.microstructure_features import (
            MicrostructureFeatureExtractor,
        )

        self._micro_extractor = MicrostructureFeatureExtractor(interval=interval)

        from sibyl.domains.shared.fomc_analysis import FOMCMinutesAnalyzer

        self._fomc_analyzer = FOMCMinutesAnalyzer()

    def _bars(self, days: float) -> int:
        """Convert a day-count lookback to bar-count for the configured interval."""
        return max(1, int(days * self._bpd))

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
        options_chain: pd.DataFrame | None = None,
        cross_asset_iv: float | None = None,
        hmm_regime: dict[str, float] | None = None,
        coinmetrics_data: dict[str, pd.DataFrame] | None = None,
        exchange_flow_data: dict[str, pd.DataFrame] | None = None,
        news_sentiment: object | None = None,
        llm_signals: object | None = None,
        defi_data: dict[str, pd.DataFrame] | None = None,
        onchain_data: dict[str, pd.DataFrame] | None = None,
        social_sentiment: object | None = None,
        adverse_selection_score: float | None = None,
        dollar_bar_data: dict[str, float] | None = None,
        ipc_vol_regime: dict | None = None,
        ipc_vol_arb: dict | None = None,
        cross_domain_econ: dict[str, float] | None = None,
        kol_signals: dict[str, float] | None = None,
        kalshi_market: dict[str, int | float] | None = None,
        mev_signals: dict[str, float] | None = None,
        fitted_surface: object | None = None,
        lob_orderbook: Any = None,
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
            fear_greed: Optional Fear & Greed Index DataFrame with columns: timestamp, value.
            options_chain: Optional Deribit options chain DataFrame with columns:
                timestamp, total_oi, max_pain_strike, net_gamma, put_call_oi_ratio, nearest_expiry.
            cross_asset_iv: Optional implied vol for the paired asset (BTC gets ETH IV, vice versa).
            hmm_regime: Optional pre-computed HMM regime features from HMMRegimeDetector.predict().
                Dict with keys: hmm_regime, hmm_bull_prob, hmm_bear_prob.
            coinmetrics_data: Optional dict of metric → DataFrame with columns: timestamp, value.
                From Coin Metrics: AdrActCnt, NVTAdj, CapRealUSD, CapMVRVCur, SplyActPct.
            exchange_flow_data: Optional dict of metric → DataFrame with columns: timestamp, value.
                From CryptoQuant: exchange_reserve, exchange_inflow, exchange_outflow,
                exchange_netflow, miner_outflow.
            news_sentiment: Optional ``NewsSentimentSnapshot`` from ``NewsSentimentAnalyzer``.
                Pre-fetched in the trading pipeline.  Pass ``None`` to get NaN defaults.
            fitted_surface: Optional serve-time ``FittedVolSurface``
                (``implied_density.get_fitted_surface``, TTL-cached in the
                plugin's prediction context). When present the surface
                features are read off it instead of refitting per contract,
                and the implied-bracket-prior features become computable.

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

        # --- Market microstructure features (8) ---
        features.update(self._micro_extractor.extract(close, high, low, volume))

        # --- Derivatives features (4) ---
        features.update(self._derivatives_features(funding_rates, open_interest, as_of))

        # --- Implied vol feature (1) ---
        features["implied_vol"] = implied_vol if implied_vol is not None else float("nan")

        # --- Macro features (9) ---
        features.update(self._macro_features(macro, as_of))

        # --- VRP features (3) ---
        features.update(self._vrp_features(implied_vol, vol_features, close))

        # --- Event calendar features (6) ---
        features.update(self._event_calendar_features(as_of))

        # --- Cross-asset features (2) ---
        features.update(self._cross_asset_features(close, cross_asset_prices, as_of))

        # --- Support/Resistance features (2) ---
        features.update(self._sr_features(close, high, low, current_price, metadata))

        # --- Contrarian features (2) ---
        features.update(self._contrarian_features(close, volume, open_interest, as_of))

        # --- Fear & Greed features (2) ---
        features.update(self._fear_greed_features(fear_greed, as_of))

        # --- Options expiry features (3) ---
        features.update(
            self._options_expiry_features(options_chain, implied_vol, vol_features, as_of),
        )

        # --- IV skew features (3) ---
        features.update(
            self._iv_skew_features(implied_vol, vol_features, cross_asset_iv, fitted_surface),
        )

        # --- Options/GEX features (4) ---
        features.update(
            self._options_gex_features(options_chain, current_price, as_of),
        )

        # --- Options vega/theta features (2) ---
        features.update(self._options_vega_theta_features(options_chain))

        # --- Options-implied bracket prior features (3, S5a) ---
        features.update(
            self._implied_prior_features(
                fitted_surface, metadata, current_price, as_of, kalshi_market
            ),
        )

        # --- HMM regime features (3) ---
        if hmm_regime is not None:
            features.update(
                {
                    "hmm_regime": hmm_regime.get("hmm_regime", float("nan")),
                    "hmm_bull_prob": hmm_regime.get("hmm_bull_prob", float("nan")),
                    "hmm_bear_prob": hmm_regime.get("hmm_bear_prob", float("nan")),
                }
            )
        else:
            features.update(
                {
                    "hmm_regime": float("nan"),
                    "hmm_bull_prob": float("nan"),
                    "hmm_bear_prob": float("nan"),
                }
            )

        # --- Liquidation features (2) ---
        # Must run last — depends on features from derivatives, volume, and regime
        features.update(self._liquidation_features(features))

        # --- Entropy features (3) ---
        features.update(self._entropy_features(close, volume))

        # --- Vol surface features (5) ---
        features.update(
            self._extract_vol_surface_features(options_chain, current_price, as_of, fitted_surface),
        )

        # --- CUSUM structural break features (5) ---
        features.update(self._cusum_features(close))

        # --- Liquidity features (4) ---
        features.update(self._liquidity_features(close, volume))

        # --- Realized measures (5) ---
        features.update(self._realized_measure_features(close))

        # --- Network health features (5) ---
        features.update(self._network_health_features(coinmetrics_data, as_of))

        # --- Exchange flow features (5) ---
        features.update(self._exchange_flow_features(exchange_flow_data, as_of))

        # --- Seasonality features (6) ---
        features.update(self._seasonality_features(close, as_of))

        # --- FOMC sentiment features (2) ---
        features.update(self._fomc_sentiment_features(as_of))

        # --- News sentiment features (2) ---
        features.update(self._news_sentiment_features(news_sentiment))

        # --- LLM signal features (7) ---
        features.update(self._llm_signal_features(llm_signals))

        # --- DeFi liquidity features (4) ---
        features.update(self._defi_features(defi_data, as_of))

        # --- On-chain features (3) ---
        features.update(self._onchain_features(onchain_data, as_of))

        # --- Social sentiment features (3) ---
        features.update(self._social_sentiment_features(social_sentiment))

        # --- Adverse selection feature (1) ---
        features["adverse_selection_5m"] = (
            adverse_selection_score if adverse_selection_score is not None else float("nan")
        )

        # --- Dollar bar features (4) ---
        _DB_KEYS = (
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
        )
        if dollar_bar_data is not None:
            for key in _DB_KEYS:
                features[key] = dollar_bar_data.get(key, float("nan"))
        else:
            for key in _DB_KEYS:
                features[key] = float("nan")

        # --- SCOF + Dollar Speed features (3, Cat 15.1) ---
        _SCOF_KEYS = ("scof_autocorr", "dollar_speed", "scof_regime")
        if dollar_bar_data is not None:
            for key in _SCOF_KEYS:
                features[key] = dollar_bar_data.get(key, float("nan"))
        else:
            for key in _SCOF_KEYS:
                features[key] = float("nan")

        # --- OCaml DX IPC features (4) ---
        if ipc_vol_regime is not None:
            _REGIME_ORD = {"low": 0.0, "medium": 1.0, "high": 2.0}
            features["ocaml_vol_regime"] = _REGIME_ORD.get(
                ipc_vol_regime.get("vol_regime", ""),
                float("nan"),
            )
            pct = ipc_vol_regime.get("vol_percentile")
            features["ocaml_vol_percentile"] = float(pct) if pct is not None else float("nan")
        else:
            features["ocaml_vol_regime"] = float("nan")
            features["ocaml_vol_percentile"] = float("nan")

        if ipc_vol_arb is not None:
            zs = ipc_vol_arb.get("mean_zscore")
            features["vol_arb_mean_zscore"] = float(zs) if zs is not None else float("nan")
            ns = ipc_vol_arb.get("net_skew")
            features["vol_arb_net_skew"] = float(ns) if ns is not None else float("nan")
        elif fitted_surface is not None:
            # No OCaml DX engine running — Python-side fallback with the SAME
            # semantics as vol_arb.ml's summary: mean |(market_iv - fit_iv)/
            # fit_iv| and its signed mean over the chain (negative = market
            # IVs cheap vs the fitted surface). APPROXIMATION: fit + residuals
            # come from the same chain snapshot, so net skew is ~0 right after
            # a refit and only measures drift within the 300s surface TTL.
            features["vol_arb_mean_zscore"] = float(
                getattr(fitted_surface, "fit_mean_abs_rel_residual", float("nan"))
            )
            features["vol_arb_net_skew"] = float(
                getattr(fitted_surface, "fit_net_rel_residual", float("nan"))
            )
        else:
            features["vol_arb_mean_zscore"] = float("nan")
            features["vol_arb_net_skew"] = float("nan")

        # --- Logit diffusion features (4) ---
        features.update(self._logit_diffusion_features(close))

        # --- Cross-domain economics features (6) ---
        _ECON_KEYS = (
            "econ_rate_momentum",
            "econ_yield_spread_change",
            "econ_inflation_momentum",
            "econ_hawkish_prob",
            "econ_cpi_surprise_z",
            "econ_fed_sentiment",
        )
        if cross_domain_econ is not None:
            for key in _ECON_KEYS:
                features[key] = cross_domain_econ.get(key, float("nan"))
        else:
            for key in _ECON_KEYS:
                features[key] = float("nan")

        # --- Bar Portion feature (Stoikov 2024, Item 5.5) ---
        has_ohlc = all(c in df.columns for c in ("open", "high", "low", "close"))
        if has_ohlc:
            open_val = float(df["open"].iloc[-1])
            high_val = float(df["high"].iloc[-1])
            low_val = float(df["low"].iloc[-1])
            close_val = float(df["close"].iloc[-1])
            range_ = high_val - low_val
            if range_ > 1e-8:
                features["bar_portion"] = (close_val - open_val) / range_
            else:
                features["bar_portion"] = 0.0
        else:
            features["bar_portion"] = float("nan")

        # --- Cat 6: Calendar & Seasonality Signals (9) ---
        features.update(self._cat6_calendar_features(close, as_of, macro))

        # --- Cat 14.4: Momentum Speed Mixing (2) ---
        features.update(self._momentum_blend_features(close, macro))

        # --- KOL signal features (6) ---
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

        # --- MEV / DEX flow features (5) — Pillar 5 ---
        # Hydrated when CryptoModelTrainer.config.use_mev_features=True.
        # When None (default for v16b production retrains), all keys
        # default NaN — preserves byte-identical retrains.
        _MEV_KEYS = _mev_dex_keys()
        if mev_signals is not None:
            for key in _MEV_KEYS:
                features[key] = mev_signals.get(key, float("nan"))
        else:
            for key in _MEV_KEYS:
                features[key] = float("nan")

        # --- Kalshi prediction market microstructure features (6) ---
        if kalshi_market is not None:
            from sibyl.domains.crypto.features.kalshi_microstructure import (
                extract_kalshi_features,
            )

            features.update(
                extract_kalshi_features(
                    yes_bid=int(kalshi_market.get("yes_bid", 0)),
                    yes_ask=int(kalshi_market.get("yes_ask", 0)),
                    mid=int(kalshi_market.get("mid", 0)),
                    spread=int(kalshi_market.get("spread", 0)),
                    volume_24h=int(kalshi_market.get("volume", 0)),
                    open_interest=int(kalshi_market.get("open_interest", 0)),
                    # model_prob_cents is not available at feature extraction
                    # time — it requires model inference output. Passing None
                    # makes kalshi_mid_distance NaN (correct: computed post-
                    # inference in model.py if needed). Previously passed
                    # moneyness (log(S/K) in [-0.5, 0.5]) which is the wrong
                    # scale (expected [1, 99] cents).
                    model_prob_cents=None,
                )
            )
        else:
            from sibyl.domains.crypto.features.kalshi_microstructure import (
                FEATURE_NAMES as _KALSHI_NAMES,
            )

            for key in _KALSHI_NAMES:
                features[key] = float("nan")

        # --- CEX LOB order-flow features (6) — S5b ---
        # HONESTY: there is NO historical LOB corpus. Every training
        # sample predating the capture daemon (sibyl-lob-capture,
        # first enabled 2026-07) sees this family as NaN — it accrues
        # value FORWARD only. extract_cex_lob_features(None) returns
        # all-NaN, so the no-data case is honest by construction.
        from sibyl.domains.crypto.features.cex_lob import extract_cex_lob_features

        features.update(extract_cex_lob_features(lob_orderbook))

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
            "funding_rate",
            "funding_rate_7d_avg",
            "oi_change_1d",
            "oi_change_7d",
            "funding_term_premium",
            "funding_annualized_basis",
            "funding_extreme",
            "liquidation_risk_score",
            "post_liquidation_bounce",
            "implied_vol",
            "iv_rv_gap",
            "vix",
            "vix_change_7d",
            "dxy",
            "yield_10y",
            "yield_curve",
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
            "fed_funds_rate",
            "fed_funds_rate_change_60d",
            # VRP requires implied vol
            "vrp_regime",
            "vrp_zscore",
            "vrp_momentum",
            # Cross-asset requires the other asset's data
            "btc_eth_spread",
            "btc_eth_spread_zscore",
            # Contrarian uses OI data
            "contrarian_signal",
            "smart_money_indicator",
            # Fear & Greed requires external API data
            "fear_greed_index",
            "fear_greed_change_7d",
            # Options expiry requires options chain or quarterly calendar
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            # IV skew requires implied vol and/or cross-asset IV
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
            # Options/GEX requires Deribit options chain data
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            # Options vega/theta require Deribit options chain data
            "net_vega",
            "atm_theta_avg",
            # HMM regime requires pre-fitted HMMRegimeDetector
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            # Vol surface requires options chain with per-strike IV
            "vol_surface_atm_level",
            "vol_surface_skew",
            "vol_surface_curvature",
            "vol_surface_min_variance_moneyness",
            "vol_surface_smile_width",
            # eSSVI requires ≥2 expiry slices
            "vol_surface_term_slope",
            "vol_surface_power_law_gamma",
            "vol_surface_vol_of_vol",
            # Implied skewness requires SVI params
            "implied_skewness_25d",
            # Implied bracket priors require a fitted surface (+ Kalshi quote)
            "implied_bracket_prob",
            "implied_ladder_entropy",
            "implied_vs_market_prob_gap",
            # Liquidity features depend on volume quality
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
            # Network health requires Coin Metrics API data
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            # Exchange flows require CryptoQuant API data
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
            # FOMC sentiment requires local text files
            "fomc_hawkish_score",
            "fomc_surprise_delta",
            # News sentiment requires CryptoCompare News API
            "news_sentiment_score",
            "news_sentiment_volume",
            # LLM signals require Claude API
            "llm_news_sentiment",
            "llm_news_confidence",
            "llm_event_count",
            "llm_regime_risk_on",
            "llm_regime_risk_off",
            "llm_regime_regulatory_fear",
            "llm_regime_neutral",
            "llm_event_severity",
            "llm_event_type_encoded",
            "llm_event_recency_hours",
            "llm_social_sentiment",
            "llm_social_momentum",
            # DeFi liquidity requires DeFi Llama API data
            "stablecoin_supply_change_7d",
            "stablecoin_supply_zscore_30d",
            "eth_tvl_change_7d",
            "stablecoin_tvl_ratio",
            # On-chain requires Blockchain.com API data (BTC only)
            "hash_rate_change_30d",
            "mempool_size_zscore_7d",
            "tx_count_change_7d",
            # Social sentiment requires CryptoCompare social API
            "reddit_engagement_ratio",
            "social_volume_change_pct",
            "social_volume",
            # Adverse selection requires trade fill analysis
            "adverse_selection_5m",
            # Dollar bar features require aggregated bar data
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
            # SCOF features require aggregated bar data
            "scof_autocorr",
            "dollar_speed",
            "scof_regime",
            # OCaml DX IPC features require running DX engine
            "ocaml_vol_regime",
            "ocaml_vol_percentile",
            "vol_arb_mean_zscore",
            "vol_arb_net_skew",
            # Logit diffusion requires sufficient close price history
            "logit_sigma",
            "logit_jump_intensity",
            "logit_total_vol",
            "logit_post_jump",
            # Cross-domain economics signals (require economics domain)
            "econ_rate_momentum",
            "econ_yield_spread_change",
            "econ_inflation_momentum",
            "econ_hawkish_prob",
            "econ_cpi_surprise_z",
            "econ_fed_sentiment",
            # Bar portion uses OHLCV but grouped with supplementary
            "bar_portion",
            # Cat 6: Calendar & seasonality (require external data or calendar)
            "days_to_us_holiday",
            "days_to_btc_futures_expiry",
            "cross_asset_stress_flag",
            # KOL signals require Twitter scraping + NLP
            "kol_consensus_sentiment",
            "kol_consensus_confidence",
            "kol_bullish_ratio",
            "kol_regime_shift",
            "kol_shift_direction_enc",
            "kol_n_kols",
            # Kalshi prediction market features require live Kalshi API data
            "kalshi_spread_cents",
            "kalshi_book_imbalance",
            "kalshi_mid_distance",
            "kalshi_volume_rank",
            "kalshi_oi_ratio",
            "kalshi_spread_tightness",
            # MEV / DEX flow (Pillar 5) — supplementary, requires the
            # sibyl-ingest-crypto-mev daily fetcher + use_mev_features flag
            "mev_sandwich_share_7d",
            "mev_liquidation_share_7d",
            "mev_total_usd_zscore_30d",
            "dex_aggregate_volume_zscore_30d",
            "dex_aggregate_tvl_pct_change_7d",
            # CEX LOB (S5b) — requires the sibyl-lob-capture
            # daemon; NaN for all samples predating its first enable
            "lob_cex_depth_imbalance",
            "lob_cex_book_slope",
            "lob_cex_book_curvature",
            "lob_cex_relative_spread",
            "lob_cex_microprice_dev",
            "lob_cex_near_touch_depth",
        }
        return [n for n in self.feature_names() if n not in supplementary]

    def _empty_features(self) -> dict[str, float]:
        """Return dict of all features set to NaN."""
        names = [
            # Momentum
            "ret_1h",
            "ret_4h",
            "ret_1d",
            "ret_3d",
            "ret_7d",
            "ret_14d",
            "ret_30d",
            "ret_90d",
            # Volatility
            "vol_1d",
            "vol_7d",
            "vol_30d",
            "vol_90d",
            "vol_of_vol",
            "parkinson_vol",
            # Volume
            "vol_ratio_1d",
            "vol_ratio_7d",
            "vol_trend",
            "relative_volume",
            # Contract-specific
            "moneyness",
            "tte_days",
            "norm_distance",
            "iv_rv_gap",
            # Regime
            "rsi_14",
            "trend_strength",
            "drawdown_from_ath",
            # RV ratio (Item 2.5)
            "rv_ratio",
            "norm_momentum",
            "rv_regime",
            # Calendar
            "hour_sin",
            "dow_sin",
            "month_sin",
            # Microstructure (151 Trading Strategies)
            "ibs",
            "return_skewness",
            "sma_cross",
            # Market microstructure (execution-layer adapted)
            "micro_kyle_lambda",
            "micro_kyle_lambda_zscore",
            "micro_hawkes_intensity",
            "micro_hawkes_branching",
            "micro_trade_imbalance",
            "micro_spread_info_share",
            "micro_vpin",
            "micro_order_flow_toxicity",
            # Derivatives
            "funding_rate",
            "funding_rate_7d_avg",
            "oi_change_1d",
            "oi_change_7d",
            "funding_term_premium",
            "funding_annualized_basis",
            "funding_extreme",
            # Liquidation
            "liquidation_risk_score",
            "post_liquidation_bounce",
            # Implied vol
            "implied_vol",
            # Macro
            "vix",
            "vix_change_7d",
            "dxy",
            "yield_10y",
            "yield_curve",
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
            "fed_funds_rate",
            "fed_funds_rate_change_60d",
            # VRP (volatility risk premium)
            "vrp_regime",
            "vrp_zscore",
            "vrp_momentum",
            # Event calendar
            "days_to_fomc",
            "is_fomc_week",
            "days_to_cpi",
            "post_fomc_hours",
            "hours_to_fomc",
            "is_fomc_day",
            # Cross-asset
            "btc_eth_spread",
            "btc_eth_spread_zscore",
            # Support/Resistance
            "pivot_distance",
            "donchian_position",
            # Contrarian
            "contrarian_signal",
            "smart_money_indicator",
            # Fear & Greed
            "fear_greed_index",
            "fear_greed_change_7d",
            # Options expiry (Phase 2B)
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            # IV skew (Phase 2D)
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
            # Options/GEX (Phase 2A)
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            # Options vega/theta (dealer exposure)
            "net_vega",
            "atm_theta_avg",
            # HMM Regime (Phase 2C)
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            # Entropy (Phase 3C)
            "entropy_returns_20d",
            "entropy_volume_20d",
            "renyi_entropy_q2",
            # Vol surface (SVI)
            "vol_surface_atm_level",
            "vol_surface_skew",
            "vol_surface_curvature",
            "vol_surface_min_variance_moneyness",
            "vol_surface_smile_width",
            # eSSVI surface (Hendriks & Martini 2019)
            "vol_surface_term_slope",
            "vol_surface_power_law_gamma",
            "vol_surface_vol_of_vol",
            # Implied skewness (SVI 25-delta)
            "implied_skewness_25d",
            # Options-implied bracket priors (S5a — FittedVolSurface density)
            "implied_bracket_prob",
            "implied_ladder_entropy",
            "implied_vs_market_prob_gap",
            # CUSUM structural break
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
            # Liquidity (Amihud + Roll)
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
            # Realized measures (Barndorff-Nielsen)
            "realized_vol",
            "realized_kernel",
            "bipower_var",
            "jump_ratio",
            "jump_detected",
            # Network health (Coin Metrics)
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            # Exchange flows (CryptoQuant)
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
            # Seasonality (Ante 2021, Bitcoin inefficiency)
            "hour_cos",
            "dow_cos",
            "month_cos",
            "hour_return_zscore",
            "dow_return_zscore",
            "month_return_zscore",
            # FOMC sentiment (from meeting minutes text analysis)
            "fomc_hawkish_score",
            "fomc_surprise_delta",
            # News sentiment (CryptoCompare News API headline scoring)
            "news_sentiment_score",
            "news_sentiment_volume",
            # LLM signals (Claude API structured analysis + narrative regime)
            "llm_news_sentiment",
            "llm_news_confidence",
            "llm_event_count",
            "llm_regime_risk_on",
            "llm_regime_risk_off",
            "llm_regime_regulatory_fear",
            "llm_regime_neutral",
            "llm_event_severity",
            "llm_event_type_encoded",
            "llm_event_recency_hours",
            "llm_social_sentiment",
            "llm_social_momentum",
            # DeFi liquidity (DeFi Llama stablecoin supply + TVL)
            "stablecoin_supply_change_7d",
            "stablecoin_supply_zscore_30d",
            "eth_tvl_change_7d",
            "stablecoin_tvl_ratio",
            # On-chain (Blockchain.com — BTC only)
            "hash_rate_change_30d",
            "mempool_size_zscore_7d",
            "tx_count_change_7d",
            # Social sentiment (CryptoCompare social stats)
            "reddit_engagement_ratio",
            "social_volume_change_pct",
            "social_volume",
            # Adverse selection (rolling 5m fill quality)
            "adverse_selection_5m",
            # Dollar bar features (DollarBarAggregator — information arrival)
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
            # OCaml DX IPC — vol regime (2-min Deribit tick classification)
            "ocaml_vol_regime",
            "ocaml_vol_percentile",
            # OCaml DX IPC — vol arb (SVI fitter surface dislocation)
            "vol_arb_mean_zscore",
            "vol_arb_net_skew",
            # Logit diffusion calibrator (jump-diffusion in logit space)
            "logit_sigma",
            "logit_jump_intensity",
            "logit_total_vol",
            "logit_post_jump",
            # Cross-domain economics signals (FRED/economics model)
            "econ_rate_momentum",
            "econ_yield_spread_change",
            "econ_inflation_momentum",
            "econ_hawkish_prob",
            "econ_cpi_surprise_z",
            "econ_fed_sentiment",
            # Bar Portion (Stoikov 2024, Item 5.5)
            "bar_portion",
            # Cat 6: Calendar & Seasonality Signals
            "hour_utc_22_to_24",  # BTC intraday seasonality (6.3)
            "hour_of_week",  # Continuous 0-167 encoding (6.3)
            "logit_price",  # Log-odds transform of close (6.5)
            "logit_return",  # First-diff of logit prices (6.5)
            "days_to_month_end",  # Turn-of-month effect (6.6)
            "days_to_us_holiday",  # Pre-holiday drift (6.7)
            "btc_at_5d_high",  # BTC at 5-day max flag (6.7)
            "days_to_btc_futures_expiry",  # CME BTC futures last Friday (6.7)
            "cross_asset_stress_flag",  # Multi-asset stress reversal (6.10)
            # SCOF + Dollar Speed (Cat 15.1)
            "scof_autocorr",  # Lag-1 autocorr of buy_volume_pct
            "dollar_speed",  # Avg $/sec in volume time
            "scof_regime",  # 0=low, 1=normal, 2=high
            # Momentum Speed Mixing (Cat 14.4)
            "momentum_blend_3m_12m",  # Weighted 3M+12M momentum, regime-tilted
            "momentum_speed_regime",  # 0=slow(12M), 1=mixed, 2=fast(3M)
            # KOL Signals (6)
            "kol_consensus_sentiment",
            "kol_consensus_confidence",
            "kol_bullish_ratio",
            "kol_regime_shift",
            "kol_shift_direction_enc",
            "kol_n_kols",
            # Kalshi prediction market microstructure (6)
            "kalshi_spread_cents",
            "kalshi_book_imbalance",
            "kalshi_mid_distance",
            "kalshi_volume_rank",
            "kalshi_oi_ratio",
            "kalshi_spread_tightness",
            # MEV / DEX flow (5) — Pillar 5
            "mev_sandwich_share_7d",
            "mev_liquidation_share_7d",
            "mev_total_usd_zscore_30d",
            "dex_aggregate_volume_zscore_30d",
            "dex_aggregate_tvl_pct_change_7d",
            # CEX LOB order-flow (6) — S5b, forward-accruing
            # (no historical corpus: NaN before the capture daemon)
            "lob_cex_depth_imbalance",
            "lob_cex_book_slope",
            "lob_cex_book_curvature",
            "lob_cex_relative_spread",
            "lob_cex_microprice_dev",
            "lob_cex_near_touch_depth",
        ]
        return {n: float("nan") for n in names}

    # --- Feature group implementations ---

    def _momentum_features(self, close: np.ndarray) -> dict[str, float]:
        """Log returns at various lookback periods.

        Delegates to ``features.momentum.extract_momentum_features``.
        """
        return extract_momentum_features(close, self._bars)

    def _volatility_features(
        self,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
    ) -> dict[str, float]:
        """Realized vol and Parkinson estimator.

        Delegates to ``features.volatility.extract_volatility_features``.
        """
        return extract_volatility_features(close, high, low, self._bars)

    def _volume_features(self, volume: np.ndarray) -> dict[str, float]:
        """Volume ratios and trends."""
        features: dict[str, float] = {}
        n = len(volume)
        b7 = self._bars(7)
        b30 = self._bars(30)
        b90 = self._bars(90)

        # Volume ratio: recent / average
        if n >= 1:
            avg_7 = np.mean(volume[-b7:]) if n >= b7 else np.mean(volume)
            avg_30 = np.mean(volume[-b30:]) if n >= b30 else np.mean(volume)
            current_vol = volume[-1]

            features["vol_ratio_1d"] = float(current_vol / avg_7) if avg_7 > 0 else float("nan")
            features["vol_ratio_7d"] = float(avg_7 / avg_30) if avg_30 > 0 else float("nan")

            # Volume trend: slope of last 7 days
            if n >= b7:
                x = np.arange(b7, dtype=float)
                y = volume[-b7:]
                if np.std(y) > 0:
                    features["vol_trend"] = float(np.corrcoef(x, y)[0, 1])
                else:
                    features["vol_trend"] = 0.0
            else:
                features["vol_trend"] = float("nan")

            # Relative volume (current vs 90d avg)
            avg_90 = np.mean(volume[-b90:]) if n >= b90 else np.mean(volume)
            features["relative_volume"] = (
                float(current_vol / avg_90) if avg_90 > 0 else float("nan")
            )
        else:
            features.update(
                {
                    "vol_ratio_1d": float("nan"),
                    "vol_ratio_7d": float("nan"),
                    "vol_trend": float("nan"),
                    "relative_volume": float("nan"),
                }
            )

        return features

    def _contract_features(
        self,
        current_price: float,
        metadata: ContractMetadata,
        as_of: datetime,
        implied_vol: float | None = None,
        vol_features: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Contract-specific features: moneyness, TTE, distance to strike.

        ``tte_days`` is the horizon to the VENUE's settlement instant, via the
        one crypto expiry contract (``domains/crypto/expiry.py``) — the same
        instant ``_implied_prior_features`` and ``model._time_to_expiry`` use,
        so one feature vector carries one horizon. This used to rebuild the
        expiry as ``23:59:59`` on the UTC expiry day, discarding the ET hour
        the parser had already resolved; Kalshi runs one crypto event per
        Eastern hour, so that was wrong for every recorded row (1,875,551 of
        1,875,551, gmk 2026-09-16; median ``tte_days`` inflated 28.5x).
        """
        strike = metadata.extra.get("strike", 0)

        tte_days = time_to_expiry_days(metadata.extra, as_of)
        if tte_days is None:
            # Unparseable or absent expiry metadata. NaN, never a substitute
            # date: the old `expiry_year=2026, month=6, day=15` defaults gave a
            # contract with no expiry a plausible horizon and a finite
            # norm_distance, which nothing downstream could distinguish from a
            # real one.
            return {
                "moneyness": float("nan"),
                "tte_days": float("nan"),
                "norm_distance": float("nan"),
                "iv_rv_gap": float("nan"),
            }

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
        b14 = self._bars(14)

        # RSI(14 days)
        if n >= b14 + 1:
            deltas = np.diff(close[-(b14 + 1) :])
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

        # Trend strength: R² of linear regression on last 30 days
        b30 = self._bars(30)
        if n >= b30:
            x = np.arange(b30, dtype=float)
            y = close[-b30:]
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

        # RV ratio and normalized momentum (Item 2.5)
        b5 = self._bars(5)
        b30 = self._bars(30)
        features["rv_ratio"] = float("nan")
        features["norm_momentum"] = float("nan")
        features["rv_regime"] = float("nan")

        if n >= b30 + 1:
            log_ret = np.diff(np.log(close))
            rv_5d = float(np.std(log_ret[-b5:])) if len(log_ret) >= b5 else 0.0
            rv_30d = float(np.std(log_ret[-b30:]))
            if rv_30d > 1e-15:
                rv_ratio = rv_5d / rv_30d
                features["rv_ratio"] = rv_ratio
                # Normalized momentum: return / vol (risk-adjusted)
                if rv_5d > 1e-15:
                    mom = (close[-1] / close[-b5] - 1.0) if b5 <= n else 0.0
                    features["norm_momentum"] = mom / rv_5d
                    # RV regime: expansion+positive mom → 2, contraction → 0, else → 1
                    if rv_ratio > 1.2 and mom > 0:
                        features["rv_regime"] = 2.0  # expansion
                    elif rv_ratio < 0.8:
                        features["rv_regime"] = 0.0  # contraction
                    else:
                        features["rv_regime"] = 1.0  # neutral

        return features

    def _calendar_features(self, as_of: datetime) -> dict[str, float]:
        """Cyclical calendar features. Delegates to ``features.calendar``."""
        return extract_calendar_features(as_of)

    def _derivatives_features(
        self,
        funding_rates: pd.DataFrame | None,
        open_interest: pd.DataFrame | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Funding rate, open interest, and funding term structure features."""
        features: dict[str, float] = {
            "funding_rate": float("nan"),
            "funding_rate_7d_avg": float("nan"),
            "oi_change_1d": float("nan"),
            "oi_change_7d": float("nan"),
            "funding_term_premium": float("nan"),
            "funding_annualized_basis": float("nan"),
            "funding_extreme": float("nan"),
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

                # --- Funding term structure features (Phase 1C) ---
                funding_rate = features["funding_rate"]
                funding_7d_avg = features["funding_rate_7d_avg"]

                # Term premium: 7d avg - current (term structure slope)
                if not math.isnan(funding_7d_avg):
                    features["funding_term_premium"] = funding_7d_avg - funding_rate

                # Annualized basis: funding * 3 * 365 (8h funding → annual)
                features["funding_annualized_basis"] = funding_rate * 3.0 * 365.0

                # Extreme flag: |funding| > 0.1%/8h = cascade risk
                features["funding_extreme"] = 1.0 if abs(funding_rate) > 0.001 else 0.0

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

    def _liquidation_features(
        self,
        prior_features: dict[str, float],
    ) -> dict[str, float]:
        """Liquidation cascade indicator features (Phase 1D).

        Composite risk signals derived from previously computed features.
        - liquidation_risk_score: sum of funding_extreme + high OI + declining vol,
          normalized to [0, 1].
        - post_liquidation_bounce: RSI oversold after volume spike (mean-reversion).
        """
        features: dict[str, float] = {
            "liquidation_risk_score": float("nan"),
            "post_liquidation_bounce": float("nan"),
        }

        # --- Liquidation risk score ---
        funding_extreme = prior_features.get("funding_extreme", float("nan"))
        oi_change_7d = prior_features.get("oi_change_7d", float("nan"))
        vol_ratio_1d = prior_features.get("vol_ratio_1d", float("nan"))

        # Only compute if at least one input is available
        if not (
            math.isnan(funding_extreme) and math.isnan(oi_change_7d) and math.isnan(vol_ratio_1d)
        ):
            score = 0.0
            if not math.isnan(funding_extreme) and funding_extreme > 0.5:
                score += 1.0
            if not math.isnan(oi_change_7d) and oi_change_7d > 0.15:
                score += 1.0
            if not math.isnan(vol_ratio_1d) and vol_ratio_1d < 0.8:
                score += 1.0
            features["liquidation_risk_score"] = score / 3.0

        # --- Post-liquidation bounce ---
        rsi_14 = prior_features.get("rsi_14", float("nan"))
        relative_volume = prior_features.get("relative_volume", float("nan"))

        if not math.isnan(rsi_14) and not math.isnan(relative_volume):
            features["post_liquidation_bounce"] = (
                1.0 if rsi_14 < 30.0 and relative_volume > 2.0 else 0.0
            )

        return features

    def _macro_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Macro indicator features. Delegates to ``features.macro``."""
        return extract_macro_features(macro, as_of)

    def _microstructure_features(
        self,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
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

        # Return skewness: rolling 20-day skewness
        b20 = self._bars(20)
        if n >= b20 + 1:
            log_returns = np.diff(np.log(close[-(b20 + 1) :]))
            mean_r = np.mean(log_returns)
            std_r = np.std(log_returns)
            if std_r > 1e-10:
                features["return_skewness"] = float(np.mean(((log_returns - mean_r) / std_r) ** 3))

        # SMA cross: SMA(50d) vs SMA(200d) — binary trend regime
        b50 = self._bars(50)
        b200 = self._bars(200)
        if n >= b200:
            sma_50 = float(np.mean(close[-b50:]))
            sma_200 = float(np.mean(close[-b200:]))
            features["sma_cross"] = 1.0 if sma_50 > sma_200 else 0.0
        elif n >= b50:
            # Fallback: compare SMA(50d) to full-history SMA if < 200d bars
            sma_50 = float(np.mean(close[-b50:]))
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
        b30 = self._bars(30)
        b5 = self._bars(5)
        b60 = self._bars(60)
        min_vrp_bars = b30 + b5
        if len(log_returns) >= min_vrp_bars:
            # Compute rolling 30d realized vol for the last 30 windows
            trailing_rvs = []
            for i in range(max(0, len(log_returns) - b60), len(log_returns) - b30 + 1):
                trailing_rvs.append(float(np.std(log_returns[i : i + b30])))

            if len(trailing_rvs) >= 5:
                # VRP series: use current IV against each trailing RV
                vrp_series = np.array([implied_vol / rv if rv > 0 else 0 for rv in trailing_rvs])
                vrp_mean = float(np.mean(vrp_series))
                vrp_std = float(np.std(vrp_series))
                if vrp_std > 1e-10:
                    features["vrp_zscore"] = (vrp_ratio - vrp_mean) / vrp_std

        # VRP momentum: compare current VRP ratio to 5d-ago VRP ratio
        if len(log_returns) >= min_vrp_bars:
            has_enough = len(log_returns) >= min_vrp_bars
            rv_5d_ago = float(np.std(log_returns[-(b30 + b5) : -b5])) if has_enough else 0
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
            CalendarContract,
            days_until_next_cpi,
            days_until_next_fomc,
            hours_since_last_fomc,
            is_fomc_week,
        )

        # Crypto's trainer builds features through THIS extractor, so train and
        # serve are consistent on the instant contract. `days_to_fomc` is in the
        # deployed crypto_v16b feature list, so switching this to the civil-day
        # contract would hand the model a distribution it never saw — CREATING a
        # skew rather than removing one. It moves at the next crypto retrain, not
        # before. (Economics is the opposite case: R-trained, so its serving path
        # was the divergent one.)
        c = CalendarContract.INSTANT

        days_to_fomc = days_until_next_fomc(as_of, contract=c)

        return {
            "days_to_fomc": float(days_to_fomc),
            "is_fomc_week": 1.0 if is_fomc_week(as_of, contract=c) else 0.0,
            "days_to_cpi": float(days_until_next_cpi(as_of, contract=c)),
            "post_fomc_hours": hours_since_last_fomc(as_of, contract=c),
            # Phase 1F: FOMC intraday effect features
            "hours_to_fomc": float(days_to_fomc * 24),
            "is_fomc_day": 1.0 if days_to_fomc == 0 else 0.0,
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
        lookback = min(self._bars(30), len(close) - 1, len(ca_close) - 1)
        if lookback >= self._bars(7):
            spreads = []
            for i in range(1, lookback + 1):
                idx = -i
                idx_prev = -(i + 1)
                if abs(idx_prev) <= len(close) and abs(idx_prev) <= len(ca_close):
                    r_self = math.log(close[idx] / close[idx_prev]) if close[idx_prev] > 0 else 0.0
                    r_cross = (
                        math.log(ca_close[idx] / ca_close[idx_prev])
                        if ca_close[idx_prev] > 0
                        else 0.0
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

        # Donchian position: where current price sits in 20-day range [0, 1]
        donchian_n = min(self._bars(20), n)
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
        b7 = self._bars(7)
        b30 = self._bars(30)
        if n < b7 + 1:
            return features

        # Mean-reversion score: negative of 7d return (positive = oversold)
        if close[-(b7 + 1)] > 0:
            ret_7d = math.log(close[-1] / close[-(b7 + 1)])
            mean_rev_score = -ret_7d
        else:
            return features

        # Volume spike: current volume / 30d average volume - 1 (0 = average)
        avg_vol_30 = float(np.mean(volume[-b30:])) if n >= b30 else float(np.mean(volume))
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
        features["contrarian_signal"] = mean_rev_score * max(0.0, vol_spike) * max(0.0, oi_growth)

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
                features["smart_money_indicator"] = (
                    -price_change
                    * oi_change
                    / max(
                        abs(close[-2]) * max(abs(float(oi["oi"].iloc[-2])), 1.0),
                        1e-10,
                    )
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

    # --- Options / IV feature groups ---

    def _next_quarterly_expiry(self, as_of: datetime) -> datetime:
        """Compute next Deribit quarterly expiry (last Friday of Mar/Jun/Sep/Dec)."""
        import calendar

        quarterly_months = [3, 6, 9, 12]
        year = as_of.year
        for month in quarterly_months:
            # Last Friday of the month
            last_day = calendar.monthrange(year, month)[1]
            last_date = datetime(year, month, last_day, 8, 0, 0, tzinfo=UTC)
            # Walk back to Friday (weekday 4)
            while last_date.weekday() != 4:
                last_date = last_date.replace(day=last_date.day - 1)
            if last_date > as_of:
                return last_date
        # Wrap to next year
        month = 3
        last_day = calendar.monthrange(year + 1, month)[1]
        last_date = datetime(year + 1, month, last_day, 8, 0, 0, tzinfo=UTC)
        while last_date.weekday() != 4:
            last_date = last_date.replace(day=last_date.day - 1)
        return last_date

    def _options_expiry_features(
        self,
        options_chain: pd.DataFrame | None,
        implied_vol: float | None,
        vol_features: dict[str, float],
        as_of: datetime,
    ) -> dict[str, float]:
        """Options expiry cycle features (Phase 2B).

        Captures vol compression before major expirations and expansion after.
        Dec 2025 quarterly expiry ($27B) showed BTC pinning near max pain.

        - days_to_deribit_expiry: Days until nearest Deribit options expiry.
        - expiry_week_flag: Binary 1.0 if within 7 days of a quarterly expiry.
        - iv_term_structure_slope: Ratio of short-term to long-term IV
          (approximated via vol_7d / vol_30d when options data unavailable).
        """
        features: dict[str, float] = {
            "days_to_deribit_expiry": float("nan"),
            "expiry_week_flag": float("nan"),
            "iv_term_structure_slope": float("nan"),
        }

        # --- Days to nearest expiry ---
        if (
            options_chain is not None
            and not options_chain.empty
            and "nearest_expiry" in options_chain.columns
        ):
            # Use live expiry data from options chain
            latest_row = options_chain.iloc[-1]
            nearest_expiry = latest_row["nearest_expiry"]
            if nearest_expiry is not None and not (
                isinstance(nearest_expiry, float) and math.isnan(nearest_expiry)
            ):
                # Convert to datetime if needed
                if isinstance(nearest_expiry, pd.Timestamp):
                    nearest_expiry = nearest_expiry.to_pydatetime()
                if hasattr(nearest_expiry, "total_seconds"):
                    # Already a timedelta — shouldn't happen but guard
                    days = nearest_expiry.total_seconds() / 86400.0
                else:
                    # Ensure timezone awareness matches
                    if nearest_expiry.tzinfo is None and as_of.tzinfo is not None:
                        nearest_expiry = nearest_expiry.replace(tzinfo=UTC)
                    elif nearest_expiry.tzinfo is not None and as_of.tzinfo is None:
                        nearest_expiry = nearest_expiry.replace(tzinfo=None)
                    days = (nearest_expiry - as_of).total_seconds() / 86400.0
                features["days_to_deribit_expiry"] = max(0.0, days)
        else:
            # Fallback: compute from standard quarterly expiry cycle
            next_q = self._next_quarterly_expiry(as_of)
            features["days_to_deribit_expiry"] = max(
                0.0,
                (next_q - as_of).total_seconds() / 86400.0,
            )

        # --- Expiry week flag ---
        # Always based on quarterly expiry (major expiry events)
        next_quarterly = self._next_quarterly_expiry(as_of)
        days_to_quarterly = (next_quarterly - as_of).total_seconds() / 86400.0
        features["expiry_week_flag"] = 1.0 if days_to_quarterly <= 7.0 else 0.0

        # --- IV term structure slope ---
        # Ratio of short-term to long-term IV; approximated from realized vols
        # when options term structure data is unavailable
        vol_7d = vol_features.get("vol_7d")
        vol_30d = vol_features.get("vol_30d")

        if (
            vol_7d is not None
            and vol_30d is not None
            and not math.isnan(vol_7d)
            and not math.isnan(vol_30d)
            and vol_30d > 1e-10
        ):
            features["iv_term_structure_slope"] = vol_7d / vol_30d

        return features

    def _iv_skew_features(
        self,
        implied_vol: float | None,
        vol_features: dict[str, float],
        cross_asset_iv: float | None,
        fitted_surface: object | None = None,
    ) -> dict[str, float]:
        """IV skew features. Delegates to ``features.options_features``.

        ``iv_skew_25d`` surface fallback (S5a): the legacy proxy
        ``(IV - vol_7d) / vol_30d`` requires ``vol_30d > 0.01`` — per-bar
        return std on hourly bars is ~0.008, so the proxy is structurally
        NaN on the production 1h interval. When a fitted surface is
        available and the proxy is NaN, fill with the surface's normalized
        25%-log-moneyness risk reversal (``FittedVolSurface.rr25_skew`` —
        a real smile skew, positive = downside vol rich). The legacy value
        always wins when finite (train/serve consistency on daily bars).
        """
        out = extract_iv_skew_features(implied_vol, vol_features, cross_asset_iv)
        if fitted_surface is not None and math.isnan(out.get("iv_skew_25d", float("nan"))):
            try:
                skew = float(fitted_surface.rr25_skew())  # type: ignore[attr-defined]
            except (AttributeError, TypeError, ValueError):
                skew = float("nan")
            if math.isfinite(skew):
                out["iv_skew_25d"] = skew
        return out

    def _options_gex_features(
        self,
        options_chain: pd.DataFrame | None,
        current_price: float,
        as_of: datetime,
    ) -> dict[str, float]:
        """Gamma exposure (GEX) features from Deribit options chain (Phase 2A).

        Dealer gamma positioning drives short-term price dynamics:
        - Positive net gamma: dealers sell rallies / buy dips = vol suppression,
          price pins near max pain.
        - Negative net gamma: dealers buy rallies / sell dips = trend amplification,
          liquidation cascades more likely.

        Features:
        - dealer_gamma_net: Net dealer gamma from aggregated options chain.
        - gamma_flip_distance: Normalized distance from spot to gamma flip point
          (approximated as max pain, where dealer gamma changes sign).
        - max_pain_distance: Normalized distance from spot to max pain strike.
        - total_options_oi: Log-transformed total options open interest.
        """
        features: dict[str, float] = {
            "dealer_gamma_net": float("nan"),
            "gamma_flip_distance": float("nan"),
            "max_pain_distance": float("nan"),
            "total_options_oi": float("nan"),
        }

        if options_chain is None or options_chain.empty:
            return features

        # Filter to data available at as_of
        as_of_ts = _ensure_ts(as_of, options_chain["timestamp"])
        oc = options_chain[options_chain["timestamp"] <= as_of_ts]
        if oc.empty:
            return features

        latest = oc.iloc[-1]

        # --- dealer_gamma_net ---
        net_gamma = latest.get("net_gamma")
        if net_gamma is not None and not (isinstance(net_gamma, float) and math.isnan(net_gamma)):
            features["dealer_gamma_net"] = float(net_gamma)

        # --- max_pain_distance ---
        max_pain = latest.get("max_pain_strike")
        if (
            max_pain is not None
            and not (isinstance(max_pain, float) and math.isnan(max_pain))
            and current_price > 0
            and float(max_pain) > 0
        ):
            features["max_pain_distance"] = (float(max_pain) - current_price) / current_price

        # --- gamma_flip_distance ---
        # Approximate gamma flip point as max pain strike (where dealer
        # gamma transitions from net positive to net negative)
        if not math.isnan(features["max_pain_distance"]):
            features["gamma_flip_distance"] = features["max_pain_distance"]

        # --- total_options_oi ---
        total_oi = latest.get("total_oi")
        if total_oi is not None and not (isinstance(total_oi, float) and math.isnan(total_oi)):
            oi_val = float(total_oi)
            if oi_val > 0:
                features["total_options_oi"] = math.log(oi_val)

        return features

    @staticmethod
    def _options_vega_theta_features(
        options_chain: pd.DataFrame | None,
    ) -> dict[str, float]:
        """Vega/theta features. Delegates to ``features.options_features``."""
        return extract_options_vega_theta_features(options_chain)

    def _entropy_features(
        self,
        close: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """Shannon and Renyi entropy features over 20-day distributions (Phase 3C).

        Entropy measures the concentration of the return and volume distributions.
        High entropy indicates uniform / unpredictable behaviour (regime transition);
        low entropy indicates concentrated / trending behaviour.

        All values are normalized by log(n_bins) to lie in [0, 1].

        Features:
        - entropy_returns_20d: Normalized Shannon entropy of the 20-day log-return
          histogram.  High = uniform returns (regime uncertainty).
          Low = concentrated returns (strong trend or mean-reversion).
        - entropy_volume_20d: Normalized Shannon entropy of the 20-day volume
          histogram.  High = evenly-spread volume (normal conditions).
          Low = volume concentrated in a few bars (event or manipulation risk).
        - renyi_entropy_q2: Normalized Renyi entropy (q=2, "collision entropy") of
          the 20-day return histogram.  More sensitive to tail events than Shannon;
          lower values indicate more concentrated (heavy-tail) distributions.
          H_2 = -log(sum(p_i^2)) / log(n_bins).

        All three require at least 20 bars of data; otherwise NaN is returned.
        Guards prevent log(0) errors — only bins with p_i > 0 are summed.
        """
        _N_BINS = 10
        _MIN_BARS = 20
        _LOG_N_BINS = math.log(_N_BINS)  # normalization denominator

        features: dict[str, float] = {
            "entropy_returns_20d": float("nan"),
            "entropy_volume_20d": float("nan"),
            "renyi_entropy_q2": float("nan"),
        }

        n = len(close)
        if n < _MIN_BARS + 1:
            # Need at least 21 prices to compute 20 log-returns
            return features

        # --- 20 daily log-returns ---
        log_returns = np.diff(np.log(close[-(_MIN_BARS + 1) :]))  # shape: (20,)
        if np.any(~np.isfinite(log_returns)):
            return features

        # --- entropy_returns_20d (Shannon) ---
        counts_r, _ = np.histogram(log_returns, bins=_N_BINS)
        total_r = float(counts_r.sum())
        if total_r > 0:
            probs_r = counts_r / total_r
            # Shannon: H = -sum(p * log(p)) for p > 0
            nonzero_r = probs_r[probs_r > 0]
            shannon_r = float(-np.sum(nonzero_r * np.log(nonzero_r)))
            features["entropy_returns_20d"] = shannon_r / _LOG_N_BINS

            # --- renyi_entropy_q2 (Renyi q=2, collision entropy) ---
            # H_2 = -log(sum(p_i^2)) / log(n_bins)
            sum_p2 = float(np.sum(probs_r**2))
            if sum_p2 > 0:
                features["renyi_entropy_q2"] = -math.log(sum_p2) / _LOG_N_BINS

        # --- entropy_volume_20d (Shannon) ---
        n_vol = len(volume)
        if n_vol < _MIN_BARS:
            return features

        vol_window = volume[-_MIN_BARS:]
        if np.any(~np.isfinite(vol_window)):
            return features

        counts_v, _ = np.histogram(vol_window, bins=_N_BINS)
        total_v = float(counts_v.sum())
        if total_v > 0:
            probs_v = counts_v / total_v
            nonzero_v = probs_v[probs_v > 0]
            shannon_v = float(-np.sum(nonzero_v * np.log(nonzero_v)))
            features["entropy_volume_20d"] = shannon_v / _LOG_N_BINS

        return features

    def _extract_vol_surface_features(
        self,
        options_chain: pd.DataFrame | None,
        current_price: float,
        as_of: datetime,
        fitted_surface: object | None = None,
    ) -> dict[str, float]:
        """SVI volatility surface features from Deribit options chain.

        Serve path (S5a): when ``fitted_surface`` (a TTL-cached
        ``implied_density.FittedVolSurface`` from the prediction context) is
        provided, the 9 features are read off its already-fitted SVI/eSSVI
        parameters — no per-contract refit, and no dependence on this
        method's legacy ``timestamp <= as_of`` filter (which empties the
        live per-strike chain, whose ``timestamp`` column holds each row's
        EXPIRY — the bug that starved these features in production).

        Training path (no fitted_surface): builds VolPoint list from
        per-strike IV data in the options chain, fits the SVI
        parameterization, and returns the features. NaN dict when data is
        unavailable or the fit fails.

        Args:
            options_chain: DataFrame with per-strike columns: strike, iv,
                timestamp, nearest_expiry.  May also be the aggregated
                chain (no per-strike data) — in that case we skip.
            current_price: Current spot price.
            as_of: Point-in-time for filtering.
            fitted_surface: Optional pre-fitted surface (serve path).

        Returns:
            Dict of 9 surface features (float or NaN).
        """
        from sibyl.domains.crypto.vol_surface import (
            ESSVI_FEATURE_NAMES,
            VOL_SURFACE_FEATURE_NAMES,
            ESSVIFitter,
            VolPoint,
            VolSurfaceFitter,
            _svi_total_variance,
        )

        all_names = VOL_SURFACE_FEATURE_NAMES + ESSVI_FEATURE_NAMES + ["implied_skewness_25d"]
        nan_dict: dict[str, float] = {n: float("nan") for n in all_names}

        if fitted_surface is not None:
            svi_params = getattr(fitted_surface, "svi", None)
            essvi_params = getattr(fitted_surface, "essvi", None)
            result = VolSurfaceFitter().extract_features(svi_params)
            result.update(ESSVIFitter().extract_features(essvi_params))
            if svi_params is not None:
                w_put = float(_svi_total_variance(-0.25, svi_params))
                w_call = float(_svi_total_variance(0.25, svi_params))
                result["implied_skewness_25d"] = w_put - w_call
            else:
                result["implied_skewness_25d"] = float("nan")
            return result

        if options_chain is None or options_chain.empty:
            return nan_dict

        # Need per-strike IV data — columns: strike, iv
        if "strike" not in options_chain.columns or "iv" not in options_chain.columns:
            return nan_dict

        # Filter to data available at as_of
        if "timestamp" in options_chain.columns:
            as_of_ts = _ensure_ts(as_of, options_chain["timestamp"])
            oc = options_chain[options_chain["timestamp"] <= as_of_ts]
        else:
            oc = options_chain

        if oc.empty or current_price <= 0:
            return nan_dict

        # Compute tte from nearest_expiry if available
        default_tte = 7.0 / 365.25  # fallback: 7 days
        if "nearest_expiry" in oc.columns:
            nearest_expiry = oc["nearest_expiry"].iloc[-1]
            if nearest_expiry is not None and not (
                isinstance(nearest_expiry, float) and math.isnan(nearest_expiry)
            ):
                if isinstance(nearest_expiry, pd.Timestamp):
                    nearest_expiry = nearest_expiry.to_pydatetime()
                if hasattr(nearest_expiry, "tzinfo"):
                    if nearest_expiry.tzinfo is None and as_of.tzinfo is not None:
                        from datetime import UTC as _UTC

                        nearest_expiry = nearest_expiry.replace(tzinfo=_UTC)
                    elif nearest_expiry.tzinfo is not None and as_of.tzinfo is None:
                        nearest_expiry = nearest_expiry.replace(tzinfo=None)
                    tte_seconds = max(0, (nearest_expiry - as_of).total_seconds())
                    if tte_seconds > 0:
                        default_tte = tte_seconds / (365.25 * 86400)

        # Build VolPoint list
        points: list[VolPoint] = []
        for _, row in oc.iterrows():
            strike = row.get("strike")
            iv = row.get("iv")

            if strike is None or iv is None:
                continue
            try:
                strike_f = float(strike)
                iv_f = float(iv)
            except (TypeError, ValueError):
                continue

            if not math.isfinite(iv_f) or iv_f <= 0:
                continue
            if not math.isfinite(strike_f) or strike_f <= 0:
                continue

            log_m = math.log(strike_f / current_price)

            # Per-row tte if available, else use default
            tte = default_tte
            if "tte_years" in oc.columns:
                row_tte = row.get("tte_years")
                if row_tte is not None:
                    try:
                        tte_val = float(row_tte)
                        if math.isfinite(tte_val) and tte_val > 0:
                            tte = tte_val
                    except (TypeError, ValueError):
                        pass

            points.append(
                VolPoint(
                    strike=strike_f,
                    tte_years=tte,
                    iv=iv_f,
                    log_moneyness=log_m,
                )
            )

        fitter = VolSurfaceFitter()
        params = fitter.fit(points, spot=current_price)
        result = fitter.extract_features(params)

        # eSSVI: needs ≥2 expiry slices; fall back to NaN otherwise
        essvi_fitter = ESSVIFitter()
        essvi_params = essvi_fitter.fit(points, spot=current_price)
        result.update(essvi_fitter.extract_features(essvi_params))

        # Implied skewness: w(k=-0.25) - w(k=+0.25) from fitted SVI
        if params is not None:
            w_put = float(_svi_total_variance(-0.25, params))
            w_call = float(_svi_total_variance(0.25, params))
            result["implied_skewness_25d"] = w_put - w_call
        else:
            result["implied_skewness_25d"] = float("nan")

        return result

    def _implied_prior_features(
        self,
        fitted_surface: object | None,
        metadata: ContractMetadata,
        current_price: float,
        as_of: datetime,
        kalshi_market: dict[str, int | float] | None,
    ) -> dict[str, float]:
        """Options-implied bracket prior features (3, S5a).

        A pure market/options-derived family (the model's own probability is
        deliberately NOT an input):

        - ``implied_bracket_prob``: the options-implied probability of THIS
          contract's bracket at the contract horizon (implied density from
          the fitted surface integrated over [floor, cap] — see the
          ``implied_density`` module docstring for the prominent 1h-horizon
          extrapolation caveats).
        - ``implied_ladder_entropy``: normalized Shannon entropy of the
          implied distribution over a synthetic Kalshi-style partition
          around spot — how uncertain the options market is at this horizon.
        - ``implied_vs_market_prob_gap``: implied prior minus the Kalshi
          quote probability (mid, cents/100) when a REAL quote exists;
          NaN otherwise (never imputed).

        All three are NaN when there is no fitted surface, no usable
        bracket geometry, or the contract has already expired.
        """
        nan = float("nan")
        out = {
            "implied_bracket_prob": nan,
            "implied_ladder_entropy": nan,
            "implied_vs_market_prob_gap": nan,
        }
        if fitted_surface is None or current_price <= 0:
            return out

        # Contract horizon from the one crypto expiry contract — the SAME
        # instant _contract_features uses, so the merged feature vector carries
        # one horizon rather than two. (It carried two until 2026-09-16: this
        # block read the resolved ET hour while _contract_features rebuilt
        # 23:59:59 on the UTC day and ignored it.)
        tte_days = time_to_expiry_days(metadata.extra, as_of)
        if tte_days is None:
            return out
        horizon_hours = tte_days * 24.0
        if horizon_hours <= 0:
            return out

        # Bracket geometry: parser-provided strike_type/floor/cap, falling
        # back to the contract_type + strike heuristics.
        strike_type = metadata.extra.get("strike_type")
        floor = metadata.extra.get("floor")
        cap = metadata.extra.get("cap")
        if strike_type not in ("greater", "less", "between"):
            strike = metadata.extra.get("strike")
            ct = metadata.contract_type
            if ct == "price_above" and strike:
                strike_type, floor, cap = "greater", strike, None
            elif ct == "price_below" and strike:
                strike_type, floor, cap = "less", None, strike
            else:
                strike_type = None

        from sibyl.domains.crypto.implied_density import (
            implied_ladder_entropy,
            implied_prob_single,
        )

        try:
            if strike_type is not None:
                out["implied_bracket_prob"] = implied_prob_single(
                    fitted_surface,  # type: ignore[arg-type]
                    strike_type=strike_type,
                    floor=float(floor) if floor is not None else None,
                    cap=float(cap) if cap is not None else None,
                    spot=current_price,
                    horizon_hours=horizon_hours,
                )
            out["implied_ladder_entropy"] = implied_ladder_entropy(
                fitted_surface,  # type: ignore[arg-type]
                spot=current_price,
                horizon_hours=horizon_hours,
            )
        except Exception:
            # Fail-soft: a surface/geometry pathology must never block the
            # rest of feature extraction.
            logger.warning(
                "Implied bracket-prior features failed; omitting "
                "implied_bracket_prob/implied_ladder_entropy",
                exc_info=True,
            )
            return out

        # Implied-vs-market gap only where a REAL Kalshi quote exists.
        implied_p = out["implied_bracket_prob"]
        if kalshi_market is not None and not math.isnan(implied_p):
            try:
                mid = float(kalshi_market.get("mid", 0))
            except (TypeError, ValueError):
                mid = 0.0
            if 0.0 < mid < 100.0:
                out["implied_vs_market_prob_gap"] = implied_p - mid / 100.0
        return out

    def _cusum_features(
        self,
        close: np.ndarray,
        threshold: float = 0.15,
        drift: float = 0.5,
    ) -> dict[str, float]:
        """CUSUM structural break features from historical close prices.

        Runs Page's two-sided CUSUM over the log-return series to detect
        structural breaks.  The resulting statistics — current accumulator
        levels, break count, recency, and maximum statistic — let XGBoost learn
        whether recent structural instability correlates with prediction edges.

        Unlike the streaming CUSUMDetector (monitoring/cusum_detector.py) that
        operates on absolute price ticks with cooldown, this runs in batch over
        log returns.  The default threshold (0.15) is calibrated for daily
        crypto log returns (σ ≈ 0.02-0.04).

        Features:
        - cusum_pos: Current positive accumulator (upward shift signal).
        - cusum_neg: Current negative accumulator (downward shift signal).
        - cusum_break_count: Total breaks detected in the series.
        - cusum_time_since_break_pct: Fraction of series since last break (1.0 = no break).
        - cusum_max_stat: Maximum CUSUM statistic observed (peak instability).

        All five require at least 2 close prices; otherwise NaN is returned.
        """
        features: dict[str, float] = {
            "cusum_pos": float("nan"),
            "cusum_neg": float("nan"),
            "cusum_break_count": float("nan"),
            "cusum_time_since_break_pct": float("nan"),
            "cusum_max_stat": float("nan"),
        }

        if len(close) < 2:
            return features

        # Compute log returns
        with np.errstate(divide="ignore", invalid="ignore"):
            returns = np.diff(np.log(close))

        finite_mask = np.isfinite(returns)
        if not np.any(finite_mask):
            return features

        returns = returns[finite_mask]
        if len(returns) == 0:
            return features

        mean_ret = float(np.mean(returns))
        std_ret = float(np.std(returns))
        if std_ret == 0:
            std_ret = 1.0  # avoid zero drift term

        pos, neg = 0.0, 0.0
        break_count = 0
        last_break_idx = -1
        max_stat = 0.0
        drift_term = drift * std_ret

        for i, r in enumerate(returns):
            pos = max(0.0, pos + r - mean_ret - drift_term)
            neg = max(0.0, neg - r + mean_ret - drift_term)
            current_max = max(pos, neg)
            max_stat = max(max_stat, current_max)
            if current_max > threshold:
                break_count += 1
                last_break_idx = i
                pos, neg = 0.0, 0.0

        n = len(returns)
        time_since_break_pct = (n - last_break_idx) / n if last_break_idx >= 0 else 1.0

        features["cusum_pos"] = pos
        features["cusum_neg"] = neg
        features["cusum_break_count"] = float(break_count)
        features["cusum_time_since_break_pct"] = time_since_break_pct
        features["cusum_max_stat"] = max_stat

        return features

    def _liquidity_features(
        self,
        close: np.ndarray,
        volume: np.ndarray,
    ) -> dict[str, float]:
        """Amihud illiquidity and Roll spread features.

        Delegates to LiquidityFeatureExtractor, which computes:
        - amihud_illiquidity_20d / 60d: price impact per unit volume
        - roll_spread_20d / 60d: effective bid-ask spread from return autocov
        """
        return self._liquidity_extractor.extract(close, volume)

    def _realized_measure_features(self, close: np.ndarray) -> dict[str, float]:
        """Realized vol, kernel, bipower variation, and jump detection."""
        return self._realized_extractor.extract(close)

    def _network_health_features(
        self,
        coinmetrics_data: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Network health features from Coin Metrics on-chain data.

        Features:
            nvt_ratio: Network-value-to-transactions (from NVTAdj metric).
            mvrv_zscore: Market-value-to-realized-value ratio (from CapMVRVCur).
            active_addresses_change_7d: 7-day pct change in active addresses.
            realized_cap_change_30d: 30-day pct change in realized capitalization.
            supply_active_pct: Percentage of supply active in last year.
        """
        features: dict[str, float] = {
            "nvt_ratio": float("nan"),
            "mvrv_zscore": float("nan"),
            "active_addresses_change_7d": float("nan"),
            "realized_cap_change_30d": float("nan"),
            "supply_active_pct": float("nan"),
        }

        if coinmetrics_data is None:
            return features

        def _latest(metric: str) -> float | None:
            df = coinmetrics_data.get(metric)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if filtered.empty:
                return None
            return float(filtered["value"].iloc[-1])

        def _pct_change(metric: str, lookback: int) -> float | None:
            df = coinmetrics_data.get(metric)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) < lookback + 1:
                return None
            current = float(filtered["value"].iloc[-1])
            past = float(filtered["value"].iloc[-lookback - 1])
            if past == 0:
                return None
            return (current - past) / past

        nvt = _latest("NVTAdj")
        if nvt is not None:
            features["nvt_ratio"] = nvt

        mvrv = _latest("CapMVRVCur")
        if mvrv is not None:
            features["mvrv_zscore"] = mvrv

        addr_change = _pct_change("AdrActCnt", 7)
        if addr_change is not None:
            features["active_addresses_change_7d"] = addr_change

        rcap_change = _pct_change("CapRealUSD", 30)
        if rcap_change is not None:
            features["realized_cap_change_30d"] = rcap_change

        supply_active = _latest("SplyActPct")
        if supply_active is not None:
            features["supply_active_pct"] = supply_active

        return features

    def _exchange_flow_features(
        self,
        exchange_flow_data: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Exchange flow features from CryptoQuant data.

        Features:
            exchange_reserve_change_pct: 7-day pct change in exchange reserves.
            exchange_netflow_ratio: Netflow / avg daily volume (normalized).
            exchange_inflow_zscore_7d: Inflow z-score (current vs 30-day mean/std).
            miner_outflow_zscore_7d: Miner outflow z-score (BTC only).
            exchange_whale_ratio: Inflow / (Inflow + Outflow), high = selling.
        """
        features: dict[str, float] = {
            "exchange_reserve_change_pct": float("nan"),
            "exchange_netflow_ratio": float("nan"),
            "exchange_inflow_zscore_7d": float("nan"),
            "miner_outflow_zscore_7d": float("nan"),
            "exchange_whale_ratio": float("nan"),
        }

        if exchange_flow_data is None:
            return features

        def _latest(metric: str) -> float | None:
            df = exchange_flow_data.get(metric)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if filtered.empty:
                return None
            return float(filtered["value"].iloc[-1])

        def _pct_change(metric: str, lookback: int) -> float | None:
            df = exchange_flow_data.get(metric)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) < lookback + 1:
                return None
            current = float(filtered["value"].iloc[-1])
            past = float(filtered["value"].iloc[-lookback - 1])
            if past == 0:
                return None
            return (current - past) / past

        def _zscore(metric: str, window: int = 30) -> float | None:
            df = exchange_flow_data.get(metric)
            if df is None or df.empty:
                return None
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) < window:
                return None
            vals = filtered["value"].iloc[-window:].values.astype(float)
            mean = float(np.mean(vals))
            std = float(np.std(vals))
            if std < 1e-10:
                return 0.0
            current = float(vals[-1])
            return (current - mean) / std

        reserve_change = _pct_change("exchange_reserve", 7)
        if reserve_change is not None:
            features["exchange_reserve_change_pct"] = reserve_change

        # Netflow ratio: normalize netflow by average of inflow+outflow
        netflow = _latest("exchange_netflow")
        inflow = _latest("exchange_inflow")
        outflow = _latest("exchange_outflow")
        if inflow is not None and outflow is not None:
            total_flow = inflow + outflow
            if total_flow > 0:
                if netflow is not None:
                    features["exchange_netflow_ratio"] = netflow / total_flow
                # Whale ratio: inflow proportion of total flow
                features["exchange_whale_ratio"] = inflow / total_flow

        inflow_z = _zscore("exchange_inflow")
        if inflow_z is not None:
            features["exchange_inflow_zscore_7d"] = inflow_z

        miner_z = _zscore("miner_outflow")
        if miner_z is not None:
            features["miner_outflow_zscore_7d"] = miner_z

        return features

    def _seasonality_features(
        self,
        close: np.ndarray,
        as_of: datetime,
    ) -> dict[str, float]:
        """Seasonality features: cosine calendar + return z-scores.

        Complements the existing sin-encoded calendar features (hour_sin,
        dow_sin, month_sin) with cosine counterparts for full cyclical
        encoding, plus return z-scores that capture whether the current
        hour/day/month has historically anomalous returns.

        From Ante (2021): Bitcoin exhibits significant day-of-week and
        hour-of-day return anomalies that can be exploited.

        Features (6):
            hour_cos: Cosine of hour-of-day (complementing hour_sin).
            dow_cos: Cosine of day-of-week (complementing dow_sin).
            month_cos: Cosine of month (complementing month_sin).
            hour_return_zscore: Current hour's return vs all-hour mean.
            dow_return_zscore: Current weekday's return vs all-day mean.
            month_return_zscore: Current month's return vs all-month mean.
        """
        features: dict[str, float] = {
            "hour_cos": float("nan"),
            "dow_cos": float("nan"),
            "month_cos": float("nan"),
            "hour_return_zscore": float("nan"),
            "dow_return_zscore": float("nan"),
            "month_return_zscore": float("nan"),
        }

        hour = as_of.hour
        dow = as_of.weekday()
        month = as_of.month

        # Cosine counterparts to existing sin features
        features["hour_cos"] = math.cos(2 * math.pi * hour / 24)
        features["dow_cos"] = math.cos(2 * math.pi * dow / 7)
        features["month_cos"] = math.cos(2 * math.pi * (month - 1) / 12)

        # Return z-scores: how anomalous is the current period's return?
        # Need sufficient history for meaningful statistics
        n = len(close)
        if n < self._bars(30):
            return features

        # Compute bar-by-bar log returns
        log_returns = np.diff(np.log(np.maximum(close, 1e-10)))
        if len(log_returns) < self._bars(7):
            return features

        # Current bar's return
        current_ret = float(log_returns[-1])

        # Overall mean and std of returns
        mean_all = float(np.mean(log_returns))
        std_all = float(np.std(log_returns))

        if std_all > 1e-10:
            # Single overall return z-score (captures whether current bar is anomalous).
            # NOTE: hour/dow/month variants collapsed to one feature because
            # per-group stats require timestamp arrays not available here.
            # The cyclic encodings (hour_sin/cos, dow_sin/cos, month_sin/cos)
            # capture the calendar position; this captures return magnitude.
            overall_zscore = (current_ret - mean_all) / std_all
            features["hour_return_zscore"] = overall_zscore
            features["dow_return_zscore"] = overall_zscore
            features["month_return_zscore"] = overall_zscore

        return features

    def _fomc_sentiment_features(self, as_of: datetime) -> dict[str, float]:
        """FOMC meeting minutes sentiment features.

        Scores local text files of FOMC minutes for hawkish/dovish tone.
        Both features are NaN when no text files are available — XGBoost
        handles NaN natively.

        Features (2):
            fomc_hawkish_score: Net sentiment [-1, 1] from latest meeting.
            fomc_surprise_delta: Change in sentiment from prior meeting.
        """
        try:
            return self._fomc_analyzer.get_features(as_of)
        except Exception:
            return {
                "fomc_hawkish_score": float("nan"),
                "fomc_surprise_delta": float("nan"),
            }

    @staticmethod
    def _news_sentiment_features(
        news_sentiment: object | None,
    ) -> dict[str, float]:
        """News headline sentiment features.

        Extracts 2 features from a pre-fetched ``NewsSentimentSnapshot``.
        Returns NaN defaults when the snapshot is ``None`` — XGBoost handles
        NaN natively.

        Features (2):
            news_sentiment_score: Mean headline score [-1, 1].
            news_sentiment_volume: Normalized article count [0, 1].
        """
        nan = float("nan")
        if news_sentiment is None:
            return {
                "news_sentiment_score": nan,
                "news_sentiment_volume": nan,
            }
        return {
            "news_sentiment_score": getattr(
                news_sentiment,
                "news_sentiment_score",
                nan,
            ),
            "news_sentiment_volume": getattr(
                news_sentiment,
                "news_sentiment_volume",
                nan,
            ),
        }

    @staticmethod
    def _llm_signal_features(llm_signals: object | None) -> dict[str, float]:
        """LLM signal features (12).

        Features:
            llm_news_sentiment: Claude directional sentiment [-1, 1].
            llm_news_confidence: Claude confidence [0, 1].
            llm_event_count: Number of significant events detected.
            llm_regime_risk_on: Risk-on narrative probability.
            llm_regime_risk_off: Risk-off narrative probability.
            llm_regime_regulatory_fear: Regulatory fear probability.
            llm_regime_neutral: Neutral narrative probability.
            llm_event_severity: Max event magnitude (0-1).
            llm_event_type_encoded: Ordinal dominant event type (0-7).
            llm_event_recency_hours: Hours since last significant event.
            llm_social_sentiment: Claude social sentiment [-1, 1].
            llm_social_momentum: Social sentiment delta vs previous.
        """
        nan = float("nan")
        if llm_signals is None:
            return {
                "llm_news_sentiment": nan,
                "llm_news_confidence": nan,
                "llm_event_count": nan,
                "llm_regime_risk_on": nan,
                "llm_regime_risk_off": nan,
                "llm_regime_regulatory_fear": nan,
                "llm_regime_neutral": nan,
                "llm_event_severity": nan,
                "llm_event_type_encoded": nan,
                "llm_event_recency_hours": nan,
                "llm_social_sentiment": nan,
                "llm_social_momentum": nan,
            }
        return {
            "llm_news_sentiment": getattr(llm_signals, "news_sentiment", nan),
            "llm_news_confidence": getattr(llm_signals, "news_confidence", nan),
            "llm_event_count": float(getattr(llm_signals, "event_count", nan)),
            "llm_regime_risk_on": getattr(llm_signals, "regime_risk_on", nan),
            "llm_regime_risk_off": getattr(llm_signals, "regime_risk_off", nan),
            "llm_regime_regulatory_fear": getattr(
                llm_signals,
                "regime_regulatory_fear",
                nan,
            ),
            "llm_regime_neutral": getattr(llm_signals, "regime_neutral", nan),
            "llm_event_severity": getattr(llm_signals, "event_severity", nan),
            "llm_event_type_encoded": float(getattr(llm_signals, "event_type_encoded", nan)),
            "llm_event_recency_hours": getattr(llm_signals, "event_recency_hours", nan),
            "llm_social_sentiment": getattr(llm_signals, "social_sentiment", nan),
            "llm_social_momentum": getattr(llm_signals, "social_momentum", nan),
        }

    def _defi_features(
        self,
        defi_data: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """DeFi liquidity features from DeFi Llama data.

        Features (4):
            stablecoin_supply_change_7d: 7d pct change in USDT+USDC supply.
            stablecoin_supply_zscore_30d: 30d z-score of stablecoin supply.
            eth_tvl_change_7d: 7d pct change in Ethereum TVL.
            stablecoin_tvl_ratio: supply / TVL (liquidity depth).
        """
        nan = float("nan")
        features: dict[str, float] = {
            "stablecoin_supply_change_7d": nan,
            "stablecoin_supply_zscore_30d": nan,
            "eth_tvl_change_7d": nan,
            "stablecoin_tvl_ratio": nan,
        }

        if not defi_data:
            return features

        # DeFi Llama series are daily-cadence regardless of the OHLCV bar
        # interval, so lookbacks are row counts in DAYS. Scaling by
        # self._bars() (bars-per-day of the OHLCV interval) made a "7d"
        # window mean 168 daily rows at the production interval="1h" —
        # train (interval="1d") and serve silently disagreed. Mirrors
        # _network_health_features / _exchange_flow_features, which
        # already use raw day counts on their daily frames.
        b7 = 7
        b30 = 30

        # Stablecoin supply features
        supply_df = defi_data.get("stablecoin_supply")
        if supply_df is not None and not supply_df.empty:
            as_of_ts = _ensure_ts(as_of, supply_df["timestamp"])
            s = supply_df[supply_df["timestamp"] <= as_of_ts]
            col = "total_supply_usd"
            if not s.empty and col in s.columns:
                vals = s[col].values
                if len(vals) > b7 and vals[-b7 - 1] > 0:
                    features["stablecoin_supply_change_7d"] = (vals[-1] - vals[-b7 - 1]) / vals[
                        -b7 - 1
                    ]
                if len(vals) > b30:
                    window = vals[-b30:]
                    std = float(np.std(window))
                    if std > 1e-10:
                        features["stablecoin_supply_zscore_30d"] = (
                            float(vals[-1]) - float(np.mean(window))
                        ) / std

        # TVL features
        tvl_df = defi_data.get("tvl")
        latest_supply = nan
        latest_tvl = nan
        if tvl_df is not None and not tvl_df.empty:
            as_of_ts = _ensure_ts(as_of, tvl_df["timestamp"])
            t = tvl_df[tvl_df["timestamp"] <= as_of_ts]
            col = "tvl_usd"
            if not t.empty and col in t.columns:
                vals = t[col].values
                latest_tvl = float(vals[-1])
                if len(vals) > b7 and vals[-b7 - 1] > 0:
                    features["eth_tvl_change_7d"] = (vals[-1] - vals[-b7 - 1]) / vals[-b7 - 1]

        # Ratio: supply / TVL
        if supply_df is not None and not supply_df.empty:
            as_of_ts = _ensure_ts(as_of, supply_df["timestamp"])
            s = supply_df[supply_df["timestamp"] <= as_of_ts]
            if not s.empty and "total_supply_usd" in s.columns:
                latest_supply = float(s["total_supply_usd"].iloc[-1])
        if not math.isnan(latest_supply) and not math.isnan(latest_tvl) and latest_tvl > 0:
            features["stablecoin_tvl_ratio"] = latest_supply / latest_tvl

        return features

    def _onchain_features(
        self,
        onchain_data: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """On-chain features from Blockchain.com (BTC only).

        Features (3):
            hash_rate_change_30d: 30d pct change in network hash rate.
            mempool_size_zscore_7d: 7d z-score of mempool size (congestion).
            tx_count_change_7d: 7d pct change in confirmed transactions.
        """
        nan = float("nan")
        features: dict[str, float] = {
            "hash_rate_change_30d": nan,
            "mempool_size_zscore_7d": nan,
            "tx_count_change_7d": nan,
        }

        if not onchain_data:
            return features

        # Blockchain.com chart series are daily-cadence regardless of the
        # OHLCV bar interval, so lookbacks are row counts in DAYS. Scaling
        # by self._bars() NaN'd hash_rate_change_30d outright at the
        # production interval="1h" (needed >720 rows from a ~365-row daily
        # frame) and silently turned the 7d mempool/tx windows into
        # 168-day windows (train interval="1d" vs serve "1h" drift).
        # Mirrors _network_health_features / _exchange_flow_features.
        b7 = 7
        b30 = 30

        def _pct_change(df: pd.DataFrame, lookback: int) -> float:
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) <= lookback or float(filtered["value"].iloc[-lookback - 1]) == 0:
                return nan
            cur = float(filtered["value"].iloc[-1])
            prev = float(filtered["value"].iloc[-lookback - 1])
            return (cur - prev) / prev

        def _zscore(df: pd.DataFrame, window: int) -> float:
            as_of_ts = _ensure_ts(as_of, df["timestamp"])
            filtered = df[df["timestamp"] <= as_of_ts]
            if len(filtered) <= window:
                return nan
            vals = filtered["value"].values[-window:]
            std = float(np.std(vals))
            if std < 1e-10:
                return nan
            return (float(vals[-1]) - float(np.mean(vals))) / std

        hr_df = onchain_data.get("hash-rate")
        if hr_df is not None and not hr_df.empty:
            features["hash_rate_change_30d"] = _pct_change(hr_df, b30)

        mp_df = onchain_data.get("mempool-size")
        if mp_df is not None and not mp_df.empty:
            features["mempool_size_zscore_7d"] = _zscore(mp_df, b7)

        tx_df = onchain_data.get("n-transactions")
        if tx_df is not None and not tx_df.empty:
            features["tx_count_change_7d"] = _pct_change(tx_df, b7)

        return features

    @staticmethod
    def _social_sentiment_features(
        social_sentiment: object | None,
    ) -> dict[str, float]:
        """Social sentiment features. Delegates to ``features.social``."""
        return extract_social_features(social_sentiment)

    def _logit_diffusion_features(self, close: np.ndarray) -> dict[str, float]:
        """Logit jump-diffusion features (4).

        Calibrates a jump-diffusion process in logit space on the recent
        price history.  Returns calibrated volatility, jump intensity,
        total vol, and a binary post-jump flag.

        Features:
            logit_sigma: Diffusion volatility in logit space.
            logit_jump_intensity: Poisson jump rate (events/day).
            logit_total_vol: Total vol including jump contribution.
            logit_post_jump: 1.0 if last move was a jump, else 0.0.
        """
        nan = float("nan")
        defaults = {
            "logit_sigma": nan,
            "logit_jump_intensity": nan,
            "logit_total_vol": nan,
            "logit_post_jump": nan,
        }
        min_bars = self._bars(7)
        if len(close) < min_bars:
            return defaults
        try:
            from sibyl.domains.shared.logit_diffusion import (
                LogitDiffusionCalibrator,
                is_post_jump,
            )

            # Convert close prices to probabilities in (0, 1)
            # Close prices are actual asset prices — normalize to [0.01, 0.99]
            recent = close[-min_bars:]
            p_min, p_max = float(np.min(recent)), float(np.max(recent))
            if p_max <= p_min:
                return defaults
            # Map to probability space via min-max normalization
            probs = [
                max(0.01, min(0.99, (float(v) - p_min) / (p_max - p_min) * 0.98 + 0.01))
                for v in recent
            ]

            dt = (
                1 / 24
                if self._interval == "1h"
                else 1.0 / (24 / 4)
                if self._interval == "4h"
                else 1.0
            )
            calibrator = LogitDiffusionCalibrator()
            params = calibrator.fit(probs, dt=dt)

            return {
                "logit_sigma": params.sigma,
                "logit_jump_intensity": params.jump_intensity,
                "logit_total_vol": params.total_vol(),
                "logit_post_jump": 1.0 if is_post_jump(probs, params.sigma, dt=dt) else 0.0,
            }
        except Exception:
            return defaults

    # ------------------------------------------------------------------ #
    # Cat 6: Calendar & Seasonality Signals (Items 6.3, 6.5-6.7, 6.10)
    # ------------------------------------------------------------------ #

    # US market holidays (month, day) for pre-holiday drift detection
    _US_HOLIDAYS = [
        (1, 1),
        (1, 20),
        (2, 17),
        (5, 26),
        (6, 19),
        (7, 4),
        (9, 1),
        (11, 27),
        (12, 25),
    ]

    def _cat6_calendar_features(
        self,
        close: np.ndarray,
        as_of: datetime,
        macro: dict[str, pd.DataFrame] | None,
    ) -> dict[str, float]:
        """Calendar, seasonality, and log-odds features (Cat 6).

        Features (9):
            hour_utc_22_to_24: Binary — BTC 22:00-24:00 UTC window (Sharpe 1.58).
            hour_of_week: Continuous 0-167 encoding (168 hours/week).
            logit_price: Log-odds transform of normalized close price.
            logit_return: First-difference of logit prices.
            days_to_month_end: Turn-of-month proximity (0-30).
            days_to_us_holiday: Days to next US market holiday.
            btc_at_5d_high: 1.0 if close is at 5-day max, else 0.0.
            days_to_btc_futures_expiry: Days to next CME BTC futures expiry.
            cross_asset_stress_flag: 1.0 if multi-asset stress detected.
        """
        nan = float("nan")
        features: dict[str, float] = {
            "hour_utc_22_to_24": nan,
            "hour_of_week": nan,
            "logit_price": nan,
            "logit_return": nan,
            "days_to_month_end": nan,
            "days_to_us_holiday": nan,
            "btc_at_5d_high": nan,
            "days_to_btc_futures_expiry": nan,
            "cross_asset_stress_flag": nan,
        }

        # 6.3: BTC intraday seasonality (22:00-24:00 UTC, Sharpe 1.58)
        features["hour_utc_22_to_24"] = 1.0 if 22 <= as_of.hour < 24 else 0.0
        # Hour-of-week: 0 = Monday 00:00 UTC, 167 = Sunday 23:00 UTC
        features["hour_of_week"] = float(as_of.weekday() * 24 + as_of.hour)

        # 6.5: Log-odds invariant for prediction market prices
        # Logit(p) is the correct stationary quantity — prices converge to
        # 0/1 at settlement, breaking raw-price stationarity (Quant SE #1).
        n = len(close)
        if n >= 2:
            # Normalize close to [0.01, 0.99] probability space
            p_last = max(0.01, min(0.99, close[-1] / 100.0))
            p_prev = max(0.01, min(0.99, close[-2] / 100.0))
            logit_last = math.log(p_last / (1.0 - p_last))
            logit_prev = math.log(p_prev / (1.0 - p_prev))
            features["logit_price"] = logit_last
            features["logit_return"] = logit_last - logit_prev
        elif n >= 1:
            p_last = max(0.01, min(0.99, close[-1] / 100.0))
            features["logit_price"] = math.log(p_last / (1.0 - p_last))

        # 6.6: Turn-of-month effect (long at close of last day → exit 3rd day)
        import calendar as cal_mod

        _, last_day = cal_mod.monthrange(as_of.year, as_of.month)
        features["days_to_month_end"] = float(last_day - as_of.day)

        # 6.7: Pre-holiday drift + BTC at 5-day max
        days_to_holiday = self._days_to_next_us_holiday(as_of)
        if days_to_holiday is not None:
            features["days_to_us_holiday"] = float(min(days_to_holiday, 30))

        b5 = self._bars(5)
        if n >= b5 and b5 > 0:
            max_5d = float(np.max(close[-b5:]))
            features["btc_at_5d_high"] = 1.0 if close[-1] >= max_5d else 0.0

        # 6.7: CME BTC futures expiry (last Friday of each month)
        days_to_expiry = self._days_to_btc_futures_expiry(as_of)
        features["days_to_btc_futures_expiry"] = float(min(days_to_expiry, 30))

        # 6.10: Cross-asset stress reversal
        # When 2+ risk-on assets decline or safe-haven rises, flag stress
        if macro is not None:
            features["cross_asset_stress_flag"] = self._cross_asset_stress(
                macro,
                as_of,
            )

        return features

    @staticmethod
    def _days_to_next_us_holiday(as_of: datetime) -> int | None:
        """Days until next US market holiday."""
        from datetime import date

        today = as_of.date() if hasattr(as_of, "date") else as_of
        best = None
        for month, day in CryptoFeatureExtractor._US_HOLIDAYS:
            try:
                holiday = date(as_of.year, month, day)
            except ValueError:
                continue
            if holiday <= today:
                holiday = date(as_of.year + 1, month, day)
            diff = (holiday - today).days
            if best is None or diff < best:
                best = diff
        return best

    @staticmethod
    def _days_to_btc_futures_expiry(as_of: datetime) -> int:
        """Days to next CME BTC futures expiry (last Friday of month)."""
        from datetime import date
        from datetime import timedelta as td

        today = as_of.date() if hasattr(as_of, "date") else as_of
        import calendar as cal_mod

        for offset_month in range(3):
            m = as_of.month + offset_month
            y = as_of.year + (m - 1) // 12
            m = (m - 1) % 12 + 1
            _, last_day = cal_mod.monthrange(y, m)
            last_date = date(y, m, last_day)
            # Walk back to Friday (weekday 4)
            while last_date.weekday() != 4:
                last_date -= td(days=1)
            if last_date >= today:
                return (last_date - today).days
        return 30  # fallback

    @staticmethod
    def _cross_asset_stress(
        macro: dict[str, pd.DataFrame],
        as_of: datetime,
    ) -> float:
        """Detect cross-asset stress from macro data.

        Stress = 2+ of: SPY decline (VIX up), gold rise, bond rise.
        Returns 1.0 if stress detected, 0.0 otherwise.
        """
        try:
            from sibyl.domains.shared.macro_data_provider import MacroDataProvider
        except ImportError:
            return float("nan")

        stress_count = 0

        # VIX spike (>20% above 30-day average)
        vix_val = MacroDataProvider.latest_value(macro, "VIXCLS", as_of)
        if vix_val is not None:
            vix_arr = MacroDataProvider.series_array(macro, "VIXCLS", as_of, 30)
            if vix_arr is not None and len(vix_arr) >= 5:
                vix_mean = float(np.mean(vix_arr))
                if vix_mean > 0 and vix_val > vix_mean * 1.2:
                    stress_count += 1

        # Yield curve inversion (DGS10 - DGS2 < 0)
        dgs10 = MacroDataProvider.latest_value(macro, "DGS10", as_of)
        dgs2 = MacroDataProvider.latest_value(macro, "DGS2", as_of)
        if dgs10 is not None and dgs2 is not None and dgs10 < dgs2:
            stress_count += 1

        # HY spread widening (>20% above 30-day average)
        hy = MacroDataProvider.latest_value(macro, "BAMLH0A0HYM2", as_of)
        if hy is not None:
            hy_arr = MacroDataProvider.series_array(
                macro,
                "BAMLH0A0HYM2",
                as_of,
                30,
            )
            if hy_arr is not None and len(hy_arr) >= 5:
                hy_mean = float(np.mean(hy_arr))
                if hy_mean > 0 and hy > hy_mean * 1.2:
                    stress_count += 1

        return 1.0 if stress_count >= 2 else 0.0

    def _momentum_blend_features(
        self,
        close: np.ndarray,
        macro: dict | None,
    ) -> dict[str, float]:
        """Dual-speed momentum blend with regime tilt (Cat 14.4).

        Uses 30-day realized vol for regime classification.
        Thresholds: <0.02 slow (w_3m=0.3), 0.02-0.04 mixed (0.5), >0.04 fast (0.7).

        Features (2):
            momentum_blend_3m_12m: Weighted blend of 3M + 12M log returns.
            momentum_speed_regime: 0=slow(12M tilt), 1=mixed, 2=fast(3M tilt).
        """
        nan = float("nan")
        features: dict[str, float] = {
            "momentum_blend_3m_12m": nan,
            "momentum_speed_regime": nan,
        }

        n = len(close)
        b90 = self._bars(90)
        b252 = self._bars(252)

        if n <= b252 or close[-1] <= 0:
            return features

        if close[-1 - b90] <= 0 or close[-1 - b252] <= 0:
            return features

        ret_3m = math.log(close[-1] / close[-1 - b90])
        ret_12m = math.log(close[-1] / close[-1 - b252])

        # 30-day realized vol for regime
        b30 = self._bars(30)
        log_rets = np.diff(np.log(close[-b30 - 1 :]))
        rvol = float(np.std(log_rets)) if len(log_rets) > 1 else 0.0

        if rvol < 0.02:
            regime = 0  # slow
            w_3m = 0.3
        elif rvol <= 0.04:
            regime = 1  # mixed
            w_3m = 0.5
        else:
            regime = 2  # fast
            w_3m = 0.7

        features["momentum_blend_3m_12m"] = w_3m * ret_3m + (1.0 - w_3m) * ret_12m
        features["momentum_speed_regime"] = float(regime)

        return features


def _mev_dex_keys() -> tuple[str, ...]:
    """5 MEV / DEX features — Pillar 5 (sibyl.domains.crypto.mev_loader)."""
    return (
        "mev_sandwich_share_7d",
        "mev_liquidation_share_7d",
        "mev_total_usd_zscore_30d",
        "dex_aggregate_volume_zscore_30d",
        "dex_aggregate_tvl_pct_change_7d",
    )
