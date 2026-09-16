"""Economics feature extractor for prediction model.

Extracts features from FRED macro data, nowcast estimates, consensus data,
FedWatch probabilities, LLM-analyzed Fed statements, and economic calendar
events for predicting Fed rate decisions, CPI readings, GDP, and payrolls.

Two names below exist to satisfy the **train/serve feature-name contract** with
the R/Stan training scripts, which mint their own names for the per-indicator
models (see ``bayesian/train_economics_{gdp,payrolls}.R``): ``icsa_level`` and
``unemployment_level``. A name a posterior artifact declares but this extractor
never emits is not a soft failure — ``EconomicsBayesianExpert`` sets
``_require_declared_features``, so the expert raises and abstains to the
rule-based path for every contract. ``test_train_serve_feature_contract.py``
binds the two ends so a future rename cannot ship silently.

Feature groups (85 extracted; the production Bayesian v3 model consumes 15 of them):
    - Rates (5): fed_funds_rate, yield_10y, yield_2y, yield_curve, rate_momentum
    - Volatility (3): vix, vix_change_7d, vix_level (categorical)
    - Calendar (4): days_to_fomc, is_fomc_week, days_to_cpi, post_fomc_hours
    - Trend (3): dxy, dxy_change_30d, rate_trend_90d
    - Consensus (2): prior_value, surprise_direction
    - Leading (8): icsa_4wk_avg, icsa_change_4w, icsa_level, ccsa_level, ism_pmi,
                    ism_change, mfg_employment, hy_spread
    - Inflation Expectations (4): breakeven_10y, breakeven_5y5y,
                                   breakeven_change_30d, real_rate
    - Nowcast (4): gdpnow_estimate, gdpnow_change, cpinow_estimate, cpinow_change
    - Consensus V2 (4): consensus_estimate, consensus_surprise_z,
                         revision_direction, actual_vs_prior
    - Prior Actuals (5): prior_cpi_yoy, prior_gdp_qoq, prior_payrolls_k,
                          prior_unemployment, unemployment_level
    - FedWatch (4): fedwatch_hold_prob, fedwatch_cut_prob,
                     fedwatch_year_end_cuts, fedwatch_vs_model_divergence
    - Fed LLM (6): fed_hawkish_score, fed_confidence, fed_dissent_count,
                    fed_data_dependent, fed_stance_shift, fed_risk_tilt
    - FMP Macro (5): treasury_10y_realtime, sector_rotation_score,
                      market_risk_premium, fmp_defensive_rotation,
                      fmp_sector_dispersion
    - Equity-derived (6): equity_sector_rotation_score, equity_credit_spread_proxy,
                           equity_market_breadth, equity_vix_term_structure,
                           equity_earnings_beat_ratio, equity_earnings_surprise_pct
    - Crypto Vol (4): crypto_btc_vol_zscore, crypto_regime_conviction,
                       crypto_vol_spillover, crypto_fear_greed
    - Analyst Aggregate (2): equity_eps_revision_aggregate, equity_analyst_dispersion
    - Inflation Regime (4): inflation_regime, cpi_mom_2m_direction,
                             stock_bond_corr_60d, hy_oas_spread_zscore_1yr
    - Cat6 Yield/Calendar (4): fomc_pre_drift_24h, tnote_2y_roc_12m,
                                market_price_of_risk, lei_proxy
    - KOL Stress (8): mortgage_rate_30y, mortgage_rate_change_12w, housing_starts_yoy,
                       building_permits_yoy, months_supply_housing, wti_crude_level,
                       wti_crude_roc_20d, housing_energy_stress_composite
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# FRED series IDs consumed by the extractor.
# Original 5:
#   DFF, DGS10, DGS2, VIXCLS, DTWEXBGS
# New 12:
#   ICSA, CCSA, MANEMP, IPMAN, T10YIE, T5YIFR, BAMLH0A0HYM2,
#   UNRATE, CPIAUCSL, GDPC1, PAYEMS, PCE
# Note: NAPM (ISM PMI) was discontinued on FRED; IPMAN (Industrial
# Production: Manufacturing) is the closest monthly proxy.
ECONOMICS_FRED_SERIES: list[str] = [
    "DFF",
    "DGS10",
    "DGS2",
    "VIXCLS",
    "DTWEXBGS",
    "ICSA",
    "CCSA",
    "MANEMP",
    "IPMAN",
    "T10YIE",
    "T5YIFR",
    "BAMLH0A0HYM2",
    "UNRATE",
    "CPIAUCSL",
    "GDPC1",
    "PAYEMS",
    "PCE",
    # Housing + energy stress (KOL-thesis)
    "MORTGAGE30US",
    "HOUST",
    "PERMIT",
    "MSACSR",
    "DCOILWTICO",
    # Commodity coverage (audit 2026-05-21 EC1). KX-prefix contracts
    # for these are pending operator clarification; the underlying
    # FRED series ingest is wired now so when contract definitions
    # land the feature extractors already have the data.
    "DCOILBRENTEU",  # Brent crude oil ($/barrel, daily)
    "GOLDAMGBD228NLBM",  # London Bullion Market gold AM fix ($/oz)
    "WPU0121",  # Producer price index — corn (monthly)
    "WPU0122",  # Producer price index — wheat (monthly)
]


class EconomicsFeatureExtractor:
    """Extract features from macro data for economics predictions."""

    def extract(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
        *,
        prior_value: float | None = None,
        prior_surprise: float | None = None,
        nowcast_data: dict | None = None,
        consensus_data: dict | None = None,
        fedwatch_data: dict | None = None,
        fed_llm_data: dict | None = None,
        fmp_macro_data: dict | None = None,
        equity_signals: dict | None = None,
        crypto_signals: dict | None = None,
        analyst_aggregate: dict | None = None,
        cpi_reference_period: tuple[int, int] | None = None,
        cpi_prior_release: object | None = None,
    ) -> dict[str, float]:
        """Extract features at a point in time.

        Args:
            macro: Dict of FRED series_id -> DataFrame(timestamp, value).
            as_of: Point in time for feature extraction.
            prior_value: Previous release value for the indicator.
            prior_surprise: Direction of last surprise (+1/-1/0).
            nowcast_data: Dict with 'gdpnow' and/or 'cpinow' NowcastData objects.
            consensus_data: Dict with consensus estimate info.
            fedwatch_data: Dict with FedWatch features (from FedWatchFetcher).
            fed_llm_data: Dict with LLM-analyzed Fed statement features.
            crypto_signals: Dict with crypto vol spillover + fear/greed.
            analyst_aggregate: Dict with aggregate analyst sentiment.

        Returns:
            Dict of feature_name -> value.
        """
        features = self._empty_features()

        # --- Original 5 groups (17 features) ---
        features.update(self._rates_features(macro, as_of))
        features.update(self._volatility_features(macro, as_of))
        features.update(self._calendar_features(as_of))
        features.update(self._trend_features(macro, as_of))
        features.update(self._consensus_features(prior_value, prior_surprise))

        # --- New groups (33 features) ---
        features.update(self._leading_features(macro, as_of))
        features.update(self._inflation_expectations_features(macro, as_of))
        features.update(self._nowcast_features(nowcast_data))
        features.update(self._consensus_v2_features(consensus_data))
        features.update(self._prior_actuals_features(macro, as_of))
        features.update(
            self._monthly_cpi_features(
                as_of, cpi_reference_period, cpi_prior_release, nowcast_data, consensus_data
            )
        )
        features.update(self._fedwatch_features(fedwatch_data))
        features.update(self._fed_llm_features(fed_llm_data))
        features.update(self._fmp_macro_features(fmp_macro_data))
        features.update(self._equity_signal_features(equity_signals))
        features.update(self._crypto_vol_features(crypto_signals))
        features.update(self._analyst_aggregate_features(analyst_aggregate))
        features.update(self._inflation_regime_features(macro, as_of))
        features.update(self._cat6_yield_calendar_features(macro, as_of))
        features.update(self._kol_stress_features(macro))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of all feature names."""
        return list(self._empty_features().keys())

    def _empty_features(self) -> dict[str, float]:
        """Return dict of all features set to NaN."""
        names = [
            # Rates (5)
            "fed_funds_rate",
            "yield_10y",
            "yield_2y",
            "yield_curve",
            "rate_momentum",
            # Volatility (3)
            "vix",
            "vix_change_7d",
            "vix_level",
            # Calendar (4)
            "days_to_fomc",
            "is_fomc_week",
            "days_to_cpi",
            "post_fomc_hours",
            # Trend (3)
            "dxy",
            "dxy_change_30d",
            "rate_trend_90d",
            # Consensus (2)
            "prior_value",
            "surprise_direction",
            # Leading (8)
            "icsa_4wk_avg",
            "icsa_change_4w",
            "icsa_level",
            "ccsa_level",
            "ism_pmi",
            "ism_change",
            "mfg_employment",
            "hy_spread",
            # Inflation Expectations (4)
            "breakeven_10y",
            "breakeven_5y5y",
            "breakeven_change_30d",
            "real_rate",
            # Nowcast (4)
            "gdpnow_estimate",
            "gdpnow_change",
            "cpinow_estimate",
            "cpinow_change",
            "cpinow_mom_estimate",
            "consensus_cpi_mom",
            "prior_cpi_mom",
            # Consensus V2 (4)
            "consensus_estimate",
            "consensus_surprise_z",
            "revision_direction",
            "actual_vs_prior",
            # Prior Actuals (5)
            "prior_cpi_yoy",
            "prior_gdp_qoq",
            "prior_payrolls_k",
            "prior_unemployment",
            "unemployment_level",
            # FedWatch (4)
            "fedwatch_hold_prob",
            "fedwatch_cut_prob",
            "fedwatch_year_end_cuts",
            "fedwatch_vs_model_divergence",
            # Fed LLM (6)
            "fed_hawkish_score",
            "fed_confidence",
            "fed_dissent_count",
            "fed_data_dependent",
            "fed_stance_shift",
            "fed_risk_tilt",
            # FMP Macro (5)
            "treasury_10y_realtime",
            "sector_rotation_score",
            "market_risk_premium",
            "fmp_defensive_rotation",
            "fmp_sector_dispersion",
            # Equity-derived (6)
            "equity_sector_rotation_score",
            "equity_credit_spread_proxy",
            "equity_market_breadth",
            "equity_vix_term_structure",
            "equity_earnings_beat_ratio",
            "equity_earnings_surprise_pct",
            # Crypto vol spillover (4)
            "crypto_btc_vol_zscore",
            "crypto_regime_conviction",
            "crypto_vol_spillover",
            "crypto_fear_greed",
            # Analyst aggregate (2)
            "equity_eps_revision_aggregate",
            "equity_analyst_dispersion",
            # Inflation regime (Item 2.6) (4)
            "inflation_regime",
            "cpi_mom_2m_direction",
            "stock_bond_corr_60d",
            "hy_oas_spread_zscore_1yr",
            # Cat 6: Calendar & yield signals (4)
            "fomc_pre_drift_24h",  # Binary: within 24h of FOMC (6.2)
            "tnote_2y_roc_12m",  # 2Y Treasury 12M rate of change (6.4)
            "market_price_of_risk",  # Nelson-Siegel implied MPR (6.13)
            "lei_proxy",  # LEI proxy from FRED leading indicators (6.8)
            # KOL-thesis stress (8)
            "mortgage_rate_30y",
            "mortgage_rate_change_12w",
            "housing_starts_yoy",
            "building_permits_yoy",
            "months_supply_housing",
            "wti_crude_level",
            "wti_crude_roc_20d",
            "housing_energy_stress_composite",
        ]
        return {n: float("nan") for n in names}

    # -- Helpers (delegate to shared MacroDataProvider) ------------------

    @staticmethod
    def _latest_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime,
    ) -> float | None:
        """Get the latest value for a FRED series at or before as_of."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        return MacroDataProvider.latest_value(macro, series_id, as_of)

    @staticmethod
    def _change_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime,
        lookback: int,
    ) -> float | None:
        """Get the change in a FRED series over lookback observations."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        return MacroDataProvider.change_value(macro, series_id, as_of, lookback)

    @staticmethod
    def _rolling_mean(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: datetime,
        window: int,
    ) -> float | None:
        """Compute rolling mean over the last `window` observations."""
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        return MacroDataProvider.rolling_mean(macro, series_id, as_of, window)

    # -- Original feature groups ------------------------------------------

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
            CalendarContract,
            days_until_next_cpi,
            days_until_next_fomc,
            hours_since_last_fomc,
            is_fomc_week,
        )

        # `bayesian/train_economics_v3.R` computes these on R `Date` objects with
        # no timezone anywhere, compared INCLUSIVELY — so the meeting day is 0 for
        # its whole civil day. The deployed posterior lists `days_to_fomc` and
        # `is_fomc_week` among its feature_names, so serving them on the instant
        # contract fed values that never occurred at that point in training.
        c = CalendarContract.ET_CIVIL_DAY

        return {
            "days_to_fomc": float(days_until_next_fomc(as_of, contract=c)),
            "is_fomc_week": 1.0 if is_fomc_week(as_of, contract=c) else 0.0,
            "days_to_cpi": float(days_until_next_cpi(as_of, contract=c)),
            "post_fomc_hours": hours_since_last_fomc(as_of, contract=c),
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
                    else:
                        ts = ts.tz_convert(df["timestamp"].dt.tz)
                elif ts.tzinfo is not None:
                    ts = ts.tz_convert("UTC").tz_localize(None)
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

    # -- New feature groups -----------------------------------------------

    def _leading_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Leading indicators that predict macro releases 2-6 weeks ahead.

        Initial claims (ICSA) lead payrolls by ~4 weeks.
        Industrial production (IPMAN, proxy for ISM PMI) leads GDP by ~2-3 months.
        HY spreads signal recession risk.
        """
        features: dict[str, float] = {
            "icsa_4wk_avg": float("nan"),
            "icsa_change_4w": float("nan"),
            "icsa_level": float("nan"),
            "ccsa_level": float("nan"),
            "ism_pmi": float("nan"),
            "ism_change": float("nan"),
            "mfg_employment": float("nan"),
            "hy_spread": float("nan"),
        }
        if macro is None:
            return features

        # Initial jobless claims — 4-week average smooths weekly noise
        icsa_avg = self._rolling_mean(macro, "ICSA", as_of, 4)
        if icsa_avg is not None:
            features["icsa_4wk_avg"] = icsa_avg

        icsa_change = self._change_value(macro, "ICSA", as_of, 4)
        if icsa_change is not None:
            features["icsa_change_4w"] = icsa_change

        # Trailing-quarter mean claims. Consumed by the GDP per-indicator
        # posterior, which declares it as ``icsa_level``
        # (bayesian/train_economics_gdp.R). Training used ``quarterly_avg``: the
        # mean of ICSA over the trailing 90 days. ICSA is weekly, so 13
        # observations is that same window expressed in the observation-count
        # units ``_rolling_mean`` takes. This is deliberately NOT an alias of
        # ``icsa_4wk_avg`` — a 4-week mean is a different statistic, and
        # aliasing it would feed the GDP model a quantity it was not fit on.
        icsa_level = self._rolling_mean(macro, "ICSA", as_of, 13)
        if icsa_level is not None:
            features["icsa_level"] = icsa_level

        # Continued claims
        ccsa = self._latest_value(macro, "CCSA", as_of)
        if ccsa is not None:
            features["ccsa_level"] = ccsa

        # Industrial production: manufacturing (proxy for ISM PMI)
        # IPMAN is indexed (2017=100); higher = more activity
        ism = self._latest_value(macro, "IPMAN", as_of)
        if ism is not None:
            features["ism_pmi"] = ism

        ism_change = self._change_value(macro, "IPMAN", as_of, 1)
        if ism_change is not None:
            features["ism_change"] = ism_change

        # Manufacturing employment (ADP/BLS sub-component proxy)
        mfg = self._latest_value(macro, "MANEMP", as_of)
        if mfg is not None:
            features["mfg_employment"] = mfg

        # High-yield credit spread (recession risk indicator)
        hy = self._latest_value(macro, "BAMLH0A0HYM2", as_of)
        if hy is not None:
            features["hy_spread"] = hy

        return features

    def _inflation_expectations_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Market-implied inflation expectations from TIPS breakevens.

        10Y breakeven = nominal 10Y yield − TIPS 10Y yield = expected inflation.
        5Y5Y forward = market's inflation expectation for years 5-10 ahead.
        Real rate = nominal yield − breakeven = ex-ante real return.
        """
        features: dict[str, float] = {
            "breakeven_10y": float("nan"),
            "breakeven_5y5y": float("nan"),
            "breakeven_change_30d": float("nan"),
            "real_rate": float("nan"),
        }
        if macro is None:
            return features

        be10 = self._latest_value(macro, "T10YIE", as_of)
        if be10 is not None:
            features["breakeven_10y"] = be10

        be5y5y = self._latest_value(macro, "T5YIFR", as_of)
        if be5y5y is not None:
            features["breakeven_5y5y"] = be5y5y

        be_change = self._change_value(macro, "T10YIE", as_of, 20)
        if be_change is not None:
            features["breakeven_change_30d"] = be_change

        # Real rate = yield_10y − breakeven_10y
        y10 = self._latest_value(macro, "DGS10", as_of)
        if y10 is not None and be10 is not None:
            features["real_rate"] = y10 - be10

        return features

    def _nowcast_features(
        self,
        nowcast_data: dict | None,
    ) -> dict[str, float]:
        """GDPNow and CPI Nowcast features from Fed branch models."""
        features: dict[str, float] = {
            "gdpnow_estimate": float("nan"),
            "gdpnow_change": float("nan"),
            "cpinow_estimate": float("nan"),
            "cpinow_change": float("nan"),
        }
        if nowcast_data is None:
            return features

        gdp = nowcast_data.get("gdpnow")
        if gdp is not None:
            features["gdpnow_estimate"] = gdp.estimate
            if gdp.previous is not None:
                features["gdpnow_change"] = gdp.estimate - gdp.previous

        cpi = nowcast_data.get("cpinow")
        if cpi is not None:
            features["cpinow_estimate"] = cpi.estimate
            if cpi.previous is not None:
                features["cpinow_change"] = cpi.estimate - cpi.previous

        return features

    def _consensus_v2_features(
        self,
        consensus_data: dict | None,
    ) -> dict[str, float]:
        """Enhanced consensus features with surprise z-score and revision."""
        features: dict[str, float] = {
            "consensus_estimate": float("nan"),
            "consensus_surprise_z": float("nan"),
            "revision_direction": float("nan"),
            "actual_vs_prior": float("nan"),
        }
        if consensus_data is None:
            return features

        estimate = consensus_data.get("estimate")
        if estimate is not None:
            features["consensus_estimate"] = float(estimate)

        surprise_z = consensus_data.get("surprise_z")
        if surprise_z is not None:
            features["consensus_surprise_z"] = float(surprise_z)

        revision = consensus_data.get("revision_direction")
        if revision is not None:
            features["revision_direction"] = float(revision)

        actual_vs_prior = consensus_data.get("actual_vs_prior")
        if actual_vs_prior is not None:
            features["actual_vs_prior"] = float(actual_vs_prior)

        return features

    def _prior_actuals_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Actual values from previous releases for momentum tracking.

        These use the actual FRED series rather than Kalshi contract outcomes.
        """
        features: dict[str, float] = {
            "prior_cpi_yoy": float("nan"),
            "prior_gdp_qoq": float("nan"),
            "prior_payrolls_k": float("nan"),
            "prior_unemployment": float("nan"),
            "unemployment_level": float("nan"),
        }
        if macro is None:
            return features

        # CPI YoY — compute from CPIAUCSL (index level) if available
        cpi_now = self._latest_value(macro, "CPIAUCSL", as_of)
        # CPI is monthly; compare to 12 months ago (~12 observations)
        if cpi_now is not None:
            cpi_prior = self._change_value(macro, "CPIAUCSL", as_of, 12)
            if cpi_prior is not None and cpi_now > 0:
                cpi_12m_ago = cpi_now - cpi_prior
                if cpi_12m_ago > 0:
                    features["prior_cpi_yoy"] = (cpi_now / cpi_12m_ago - 1.0) * 100.0

        # GDP QoQ — GDPC1 is quarterly real GDP in billions
        gdp_now = self._latest_value(macro, "GDPC1", as_of)
        if gdp_now is not None:
            gdp_change = self._change_value(macro, "GDPC1", as_of, 1)
            if gdp_change is not None and (gdp_now - gdp_change) > 0:
                features["prior_gdp_qoq"] = (
                    (gdp_change / (gdp_now - gdp_change)) * 100.0 * 4.0
                )  # Annualized

        # Payrolls — PAYEMS is in thousands, MoM change
        payrolls_change = self._change_value(macro, "PAYEMS", as_of, 1)
        if payrolls_change is not None:
            features["prior_payrolls_k"] = payrolls_change

        # Unemployment rate
        unemp = self._latest_value(macro, "UNRATE", as_of)
        if unemp is not None:
            features["prior_unemployment"] = unemp
            # Same quantity under the name the PAYROLLS posterior was trained
            # with. bayesian/train_economics_payrolls.R computes
            # ``unemployment_level`` as latest_value(UNRATE, d) — byte-for-byte
            # the semantics of ``_latest_value`` above, just a name the R author
            # minted independently. Emitting both keeps the three artifacts that
            # declare ``prior_unemployment`` (v1, v2, global v3) working while
            # the PAYROLLS artifact, whose -479 coefficient on this feature made
            # the drift catastrophic, becomes scoreable without a retrain.
            features["unemployment_level"] = unemp

        return features

    @staticmethod
    def _monthly_cpi_features(
        as_of, period, prior, nowcast_data, consensus_data
    ) -> dict[str, float]:
        """Explicit monthly, period-matched inputs; annual feeds keep their meaning.

        Prior CPI is an original release, not a revised-index reconstruction.
        Monthly nowcast/consensus adapters must also supply target identity,
        reference year/month, and an aware observed_at timestamp.
        """
        import math

        from sibyl.domains.economics.targets import CPI_MOM_TARGET

        out = dict.fromkeys(
            ("cpinow_mom_estimate", "consensus_cpi_mom", "prior_cpi_mom"), float("nan")
        )
        if period is None:
            return out
        year, month = period
        previous = (year - 1, 12) if month == 1 else (year, month - 1)
        if prior is not None:
            try:
                if (
                    prior.target_contract == CPI_MOM_TARGET
                    and (prior.year, prior.month) == previous
                    and prior.published_at <= as_of
                    and math.isfinite(prior.value)
                ):
                    out["prior_cpi_mom"] = prior.value
            except (AttributeError, TypeError, ValueError):
                pass
        monthly = (nowcast_data or {}).get("cpinow_mom")
        sources = [
            (
                "cpinow_mom_estimate",
                vars(monthly) if monthly is not None and hasattr(monthly, "__dict__") else {},
            ),
            ("consensus_cpi_mom", consensus_data or {}),
        ]
        for name, source in sources:
            try:
                if (
                    source.get("target_contract") == CPI_MOM_TARGET
                    and (source.get("reference_year"), source.get("reference_month")) == period
                    and source["observed_at"] <= as_of
                    and math.isfinite(float(source["estimate"]))
                ):
                    out[name] = float(source["estimate"])
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _fedwatch_features(
        self,
        fedwatch_data: dict | None,
    ) -> dict[str, float]:
        """CME FedWatch market-implied rate probabilities.

        These are the highest-value single features for rate contracts —
        they represent the "smart money" consensus derived from fed funds
        futures pricing.
        """
        features: dict[str, float] = {
            "fedwatch_hold_prob": float("nan"),
            "fedwatch_cut_prob": float("nan"),
            "fedwatch_year_end_cuts": float("nan"),
            "fedwatch_vs_model_divergence": float("nan"),
        }
        if fedwatch_data is None:
            return features

        for key in features:
            val = fedwatch_data.get(key)
            if val is not None:
                try:
                    features[key] = float(val)
                except (TypeError, ValueError):
                    pass

        return features

    def _fed_llm_features(
        self,
        fed_llm_data: dict | None,
    ) -> dict[str, float]:
        """LLM-analyzed Fed statement features.

        Extracted from FOMC statements, meeting minutes, and governor speeches
        by Claude. Falls back to keyword scoring when LLM unavailable.
        """
        features: dict[str, float] = {
            "fed_hawkish_score": float("nan"),
            "fed_confidence": float("nan"),
            "fed_dissent_count": float("nan"),
            "fed_data_dependent": float("nan"),
            "fed_stance_shift": float("nan"),
            "fed_risk_tilt": float("nan"),
        }
        if fed_llm_data is None:
            return features

        for key in features:
            val = fed_llm_data.get(key)
            if val is not None:
                try:
                    features[key] = float(val)
                except (TypeError, ValueError):
                    pass

        return features

    def _fmp_macro_features(
        self,
        fmp_macro_data: dict | None,
    ) -> dict[str, float]:
        """FMP-sourced macro features (treasury, sector rotation, risk premium, dispersion).

        Parameters
        ----------
        fmp_macro_data:
            Dict with optional keys: ``treasury_rates``, ``sector_rotation_score``,
            ``market_risk_premium``, ``defensive_rotation``, ``sector_dispersion``.
        """
        features: dict[str, float] = {
            "treasury_10y_realtime": float("nan"),
            "sector_rotation_score": float("nan"),
            "market_risk_premium": float("nan"),
            "fmp_defensive_rotation": float("nan"),
            "fmp_sector_dispersion": float("nan"),
        }
        if fmp_macro_data is None:
            return features

        # Real-time 10Y yield from FMP treasury endpoint
        treasury = fmp_macro_data.get("treasury_rates")
        if isinstance(treasury, dict):
            y10 = treasury.get("10y")
            if y10 is not None:
                try:
                    features["treasury_10y_realtime"] = float(y10)
                except (TypeError, ValueError):
                    pass

        # Sector rotation score (Spearman rank correlation with hawkish template)
        rotation = fmp_macro_data.get("sector_rotation_score")
        if rotation is not None:
            try:
                features["sector_rotation_score"] = float(rotation)
            except (TypeError, ValueError):
                pass

        # Market risk premium
        mrp = fmp_macro_data.get("market_risk_premium")
        if mrp is not None:
            try:
                features["market_risk_premium"] = float(mrp)
            except (TypeError, ValueError):
                pass

        # Defensive rotation (defensive − cyclical sector return)
        dr = fmp_macro_data.get("defensive_rotation")
        if dr is not None:
            try:
                features["fmp_defensive_rotation"] = float(dr)
            except (TypeError, ValueError):
                pass

        # Sector dispersion (std of 11 sector returns)
        disp = fmp_macro_data.get("sector_dispersion")
        if disp is not None:
            try:
                features["fmp_sector_dispersion"] = float(disp)
            except (TypeError, ValueError):
                pass

        return features

    def _equity_signal_features(
        self,
        equity_signals: dict | None,
    ) -> dict[str, float]:
        """Equity-market-derived features for economics regime conditioning.

        Parameters
        ----------
        equity_signals:
            Dict from ``CrossDomainSignalProvider.get_equity_signals()`` with
            optional keys: ``sector_rotation_score``, ``credit_spread_proxy``,
            ``market_breadth``, ``vix_term_structure``,
            ``earnings_beat_ratio``, ``earnings_surprise_pct``.
        """
        features: dict[str, float] = {
            "equity_sector_rotation_score": float("nan"),
            "equity_credit_spread_proxy": float("nan"),
            "equity_market_breadth": float("nan"),
            "equity_vix_term_structure": float("nan"),
            "equity_earnings_beat_ratio": float("nan"),
            "equity_earnings_surprise_pct": float("nan"),
        }
        if equity_signals is None:
            return features

        for key in features:
            # Strip the "equity_" prefix to match signal dict keys
            signal_key = key[len("equity_") :]
            val = equity_signals.get(signal_key)
            if val is not None:
                try:
                    features[key] = float(val)
                except (TypeError, ValueError):
                    pass

        return features

    def _crypto_vol_features(
        self,
        crypto_signals: dict | None,
    ) -> dict[str, float]:
        """Crypto volatility spillover features for economics regime conditioning."""
        features: dict[str, float] = {
            "crypto_btc_vol_zscore": float("nan"),
            "crypto_regime_conviction": float("nan"),
            "crypto_vol_spillover": float("nan"),
            "crypto_fear_greed": float("nan"),
        }
        if crypto_signals is None:
            return features

        _map = {
            "crypto_btc_vol_zscore": "btc_vol_zscore_30d",
            "crypto_regime_conviction": "btc_regime_conviction",
            "crypto_vol_spillover": "crypto_vol_spillover",
            "crypto_fear_greed": "fear_greed",
        }
        for feat, sig_key in _map.items():
            val = crypto_signals.get(sig_key)
            if val is not None:
                try:
                    features[feat] = float(val)
                except (TypeError, ValueError):
                    pass
        return features

    def _analyst_aggregate_features(
        self,
        analyst_aggregate: dict | None,
    ) -> dict[str, float]:
        """Aggregate analyst estimate signals from equities universe."""
        features: dict[str, float] = {
            "equity_eps_revision_aggregate": float("nan"),
            "equity_analyst_dispersion": float("nan"),
        }
        if analyst_aggregate is None:
            return features

        for key in features:
            val = analyst_aggregate.get(key)
            if val is not None:
                try:
                    features[key] = float(val)
                except (TypeError, ValueError):
                    pass
        return features

    def _inflation_regime_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Inflation regime features for regime conditioning (Item 2.6).

        CPI MoM direction:
            2 consecutive positive MoM → UP (2)
            2 consecutive negative MoM → DOWN (0)
            else → STABLE (1)

        Also includes:
            - HY OAS z-score (1-year window)
            - Stock-bond correlation proxy (60-day rolling)
        """
        features: dict[str, float] = {
            "inflation_regime": float("nan"),
            "cpi_mom_2m_direction": float("nan"),
            "stock_bond_corr_60d": float("nan"),
            "hy_oas_spread_zscore_1yr": float("nan"),
        }
        if macro is None:
            return features

        # CPI MoM direction from CPIAUCSL
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        cpi_arr = MacroDataProvider.series_array(macro, "CPIAUCSL", as_of, 4)
        if cpi_arr is not None and len(cpi_arr) >= 3:
            # Compute MoM changes from index levels
            mom_changes = np.diff(cpi_arr)
            last_2 = mom_changes[-2:]
            if len(last_2) >= 2:
                if last_2[0] > 0 and last_2[1] > 0:
                    features["inflation_regime"] = 2.0  # UP
                    features["cpi_mom_2m_direction"] = 1.0
                elif last_2[0] < 0 and last_2[1] < 0:
                    features["inflation_regime"] = 0.0  # DOWN
                    features["cpi_mom_2m_direction"] = -1.0
                else:
                    features["inflation_regime"] = 1.0  # STABLE
                    features["cpi_mom_2m_direction"] = 0.0

        # HY OAS z-score (1-year window)
        hy_arr = MacroDataProvider.series_array(macro, "BAMLH0A0HYM2", as_of, 252)
        if hy_arr is not None and len(hy_arr) >= 20:
            hy_mean = float(np.mean(hy_arr))
            hy_std = float(np.std(hy_arr, ddof=1))
            if hy_std > 1e-10:
                hy_current = float(hy_arr[-1])
                features["hy_oas_spread_zscore_1yr"] = (hy_current - hy_mean) / hy_std

        # Stock-bond correlation proxy: correlation of DGS10 vs VIXCLS over 60 days
        y10_arr = MacroDataProvider.series_array(macro, "DGS10", as_of, 60)
        vix_arr = MacroDataProvider.series_array(macro, "VIXCLS", as_of, 60)
        if (
            y10_arr is not None
            and vix_arr is not None
            and len(y10_arr) >= 20
            and len(vix_arr) >= 20
        ):
            min_len = min(len(y10_arr), len(vix_arr))
            y10_recent = y10_arr[-min_len:]
            vix_recent = vix_arr[-min_len:]
            valid = np.isfinite(y10_recent) & np.isfinite(vix_recent)
            if valid.sum() >= 10:
                corr = float(np.corrcoef(y10_recent[valid], vix_recent[valid])[0, 1])
                if np.isfinite(corr):
                    features["stock_bond_corr_60d"] = corr

        return features

    def _cat6_yield_calendar_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
        as_of: datetime,
    ) -> dict[str, float]:
        """Yield curve, calendar, and leading indicator features (Cat 6).

        Features (4):
            fomc_pre_drift_24h: 1.0 if within 24h before next FOMC (6.2).
            tnote_2y_roc_12m: 12-month rate of change of 2Y Treasury (6.4).
            market_price_of_risk: Nelson-Siegel implied MPR from yield curve (6.13).
            lei_proxy: LEI proxy from ICSA + ISM + yield curve (6.8).
        """
        nan = float("nan")
        features: dict[str, float] = {
            "fomc_pre_drift_24h": nan,
            "tnote_2y_roc_12m": nan,
            "market_price_of_risk": nan,
            "lei_proxy": nan,
        }

        # 6.2: FOMC pre-announcement drift flag (80% of annual equity
        # premium earned in 24h before 8 FOMC meetings — Quantpedia #2)
        try:
            from sibyl.domains.shared.calendar import _FOMC_DATES

            hours_to_next = None
            for fomc in _FOMC_DATES:
                # Make as_of tz-aware if needed for comparison
                cmp_dt = as_of
                if cmp_dt.tzinfo is None and fomc.tzinfo is not None:
                    cmp_dt = cmp_dt.replace(tzinfo=UTC)
                if fomc > cmp_dt:
                    hours_to_next = (fomc - cmp_dt).total_seconds() / 3600.0
                    break
            if hours_to_next is not None and 0 < hours_to_next <= 24:
                features["fomc_pre_drift_24h"] = 1.0
            else:
                features["fomc_pre_drift_24h"] = 0.0
        except Exception:
            logger.debug("fomc_pre_drift calc failed", exc_info=True)

        if macro is None:
            return features

        from sibyl.domains.shared.macro_provider import MacroDataProvider

        # 6.4: 2Y Treasury 12M rate of change (Sharpe >0.5 over 35 years)
        dgs2_arr = MacroDataProvider.series_array(macro, "DGS2", as_of, 260)
        if dgs2_arr is not None and len(dgs2_arr) >= 252:
            current = float(dgs2_arr[-1])
            past = float(dgs2_arr[-252])
            if abs(past) > 1e-10:
                features["tnote_2y_roc_12m"] = (current - past) / abs(past)

        # 6.13: Market Price of Risk from yield curve (Nelson-Siegel)
        # Simplified: MPR ≈ (10Y - 2Y) / vol(10Y)
        dgs10_arr = MacroDataProvider.series_array(macro, "DGS10", as_of, 60)
        if dgs10_arr is not None and len(dgs10_arr) >= 20:
            dgs10_std = float(np.std(dgs10_arr[-20:], ddof=1))
            dgs10_cur = float(dgs10_arr[-1])
            dgs2_cur = MacroDataProvider.latest_value(macro, "DGS2", as_of)
            if dgs2_cur is not None and dgs10_std > 1e-10:
                term_spread = dgs10_cur - dgs2_cur
                features["market_price_of_risk"] = term_spread / dgs10_std

        # 6.8: LEI proxy (composite of ICSA, ISM, yield curve)
        # True LEI (Conference Board) requires subscription; use FRED proxies
        icsa = MacroDataProvider.latest_value(macro, "ICSA", as_of)
        icsa_change = MacroDataProvider.change_value(macro, "ICSA", as_of, 4)
        dgs10_v = MacroDataProvider.latest_value(macro, "DGS10", as_of)
        dgs2_v = MacroDataProvider.latest_value(macro, "DGS2", as_of)

        signals = []
        if icsa is not None and icsa_change is not None and icsa > 0:
            # Declining claims → positive signal
            signals.append(-icsa_change / icsa)
        if dgs10_v is not None and dgs2_v is not None:
            # Positive yield curve → positive signal
            signals.append((dgs10_v - dgs2_v) / 5.0)  # normalize
        if signals:
            features["lei_proxy"] = float(np.mean(signals))

        return features

    def _kol_stress_features(
        self,
        macro: dict[str, pd.DataFrame] | None,
    ) -> dict[str, float]:
        """KOL-thesis macro stress indicators (housing + energy).

        Computes 8 features from MORTGAGE30US, HOUST, PERMIT, MSACSR,
        and DCOILWTICO FRED series.  The composite indicator averages
        sign-adjusted, normalised components (higher = more stress).
        """
        features: dict[str, float] = {}
        if macro is None:
            return features

        # Mortgage rate (weekly series)
        mort = macro.get("MORTGAGE30US")
        if mort is not None and len(mort) > 0:
            features["mortgage_rate_30y"] = float(mort["value"].iloc[-1])
            if len(mort) >= 12:
                features["mortgage_rate_change_12w"] = float(
                    mort["value"].iloc[-1] - mort["value"].iloc[-12]
                )

        # Housing starts YoY (monthly series)
        houst = macro.get("HOUST")
        if houst is not None and len(houst) >= 12:
            latest = float(houst["value"].iloc[-1])
            year_ago = float(houst["value"].iloc[-12])
            ratio = (latest - year_ago) / max(year_ago, 1.0)
            if np.isfinite(ratio):
                features["housing_starts_yoy"] = float(np.clip(ratio, -2.0, 2.0))

        # Building permits YoY (monthly series)
        permit = macro.get("PERMIT")
        if permit is not None and len(permit) >= 12:
            latest = float(permit["value"].iloc[-1])
            year_ago = float(permit["value"].iloc[-12])
            ratio = (latest - year_ago) / max(year_ago, 1.0)
            if np.isfinite(ratio):
                features["building_permits_yoy"] = float(np.clip(ratio, -2.0, 2.0))

        # Months supply of new houses (monthly)
        msacsr = macro.get("MSACSR")
        if msacsr is not None and len(msacsr) > 0:
            features["months_supply_housing"] = float(msacsr["value"].iloc[-1])

        # WTI crude oil (daily)
        wti = macro.get("DCOILWTICO")
        if wti is not None and len(wti) > 0:
            features["wti_crude_level"] = float(wti["value"].iloc[-1])
            if len(wti) >= 20:
                features["wti_crude_roc_20d"] = float(
                    (wti["value"].iloc[-1] - wti["value"].iloc[-20])
                    / max(abs(float(wti["value"].iloc[-20])), 1e-9)
                )

        # Composite stress indicator (sign-adjusted normalised average)
        # Higher mortgage = more stress, lower housing starts = more stress,
        # higher months supply = more stress, higher oil = more stress
        valid: list[float] = []
        mort_val = features.get("mortgage_rate_30y")
        if mort_val is not None:
            valid.append(mort_val / 7.0 - 1.0)  # normalise around 7%
        housing_yoy = features.get("housing_starts_yoy")
        if housing_yoy is not None:
            valid.append(-housing_yoy)  # negative housing starts = stress
        supply_val = features.get("months_supply_housing")
        if supply_val is not None:
            valid.append(supply_val / 6.0 - 1.0)  # normalise around 6 months
        wti_val = features.get("wti_crude_level")
        if wti_val is not None:
            valid.append(wti_val / 80.0 - 1.0)  # normalise around $80

        if valid:
            features["housing_energy_stress_composite"] = float(np.mean(valid))

        return features
