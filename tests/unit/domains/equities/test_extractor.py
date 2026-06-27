"""Tests for EquitiesFeatureExtractor."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.extractor import (
    EquitiesFeatureExtractor,
    _ais_shipping_keys,
    _bls_employment_keys,
    _uspto_patents_keys,
)


@pytest.fixture
def extractor() -> EquitiesFeatureExtractor:
    return EquitiesFeatureExtractor()


def _make_ohlcv(n: int = 300, seed: int = 42) -> pd.DataFrame:
    """Create a synthetic OHLCV DataFrame with a slight uptrend."""
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    close = 100.0 + np.cumsum(rng.randn(n) * 0.5)
    close = np.maximum(close, 1.0)  # Avoid negatives

    high = close + rng.uniform(0.5, 2.0, size=n)
    low = close - rng.uniform(0.5, 2.0, size=n)
    low = np.maximum(low, 0.5)
    open_ = close + rng.uniform(-1.0, 1.0, size=n)
    volume = rng.uniform(1e6, 5e6, size=n)

    return pd.DataFrame(
        {
            "date": dates,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


# ------------------------------------------------------------------ #
#  Feature catalog                                                    #
# ------------------------------------------------------------------ #


class TestFeatureNames:
    def test_feature_names_returns_list(self, extractor: EquitiesFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert isinstance(names, list)

    def test_feature_names_count(self, extractor: EquitiesFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert (
            len(names) == 327
        )  # +2 Phase 2B (lead-time); +2 IBS extension (ibs_smoothed, ibs_percentile)

    def test_feature_names_are_strings(self, extractor: EquitiesFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert all(isinstance(n, str) for n in names)

    def test_feature_names_no_duplicates(self, extractor: EquitiesFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert len(names) == len(set(names))


class TestEmptyFeatures:
    def test_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._empty_features()
        assert all(np.isnan(v) for v in features.values())

    def test_correct_count(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._empty_features()
        # +2 Phase 2B lead-time; +2 IBS extension (ibs_smoothed, ibs_percentile)
        assert len(features) == 327


# ------------------------------------------------------------------ #
#  extract() with no data                                             #
# ------------------------------------------------------------------ #


class TestExtractNoData:
    def test_no_args_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor.extract()
        # 434 base + 11 Pillar 4 altdata (5 BLS + 3 AIS + 3 USPTO) +
        # 4 UW inst expansion (top10/smart_money/total_value/pct_of_float) +
        # 30 ADR-004 fan-out (uw_etf_passive 2 + uw_insiderflow 7 +
        # fmp_div 3 + fmp_split 2 + fmp_ipo 1 + sec_8k 6 + sec_13d 4 +
        # finnhub_earn 5) +
        # 2 Phase 2B lead-time (llm_lead_time_weeks, llm_lead_time_x_capex_ratio) +
        # 2 IBS extension (ibs_smoothed, ibs_percentile)
        # = 483.
        assert len(features) == 483
        assert all(np.isnan(v) for v in features.values())

    def test_none_prices_all_nan_technical(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor.extract(prices=None)
        assert np.isnan(features["sma_20_ratio"])
        assert np.isnan(features["rsi_14"])

    def test_empty_prices_all_nan_technical(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor.extract(prices=pd.DataFrame())
        assert np.isnan(features["sma_20_ratio"])
        assert np.isnan(features["ret_1d"])


# ------------------------------------------------------------------ #
#  Technical features                                                 #
# ------------------------------------------------------------------ #


class TestTechnicalFeatures:
    def test_sma_ratios_computed(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["sma_20_ratio"])
        assert not np.isnan(features["sma_50_ratio"])
        assert not np.isnan(features["sma_200_ratio"])

    def test_sma_20_ratio_near_one(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        # SMA ratio should be roughly around 1.0 for a random walk
        assert 0.5 < features["sma_20_ratio"] < 2.0

    def test_rsi_in_valid_range(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert 0.0 <= features["rsi_14"] <= 100.0
        assert 0.0 <= features["rsi_7"] <= 100.0

    def test_returns_computed(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["ret_1d"])
        assert not np.isnan(features["ret_5d"])
        assert not np.isnan(features["ret_21d"])

    def test_ret_1d_correct(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        close = df["close"].values
        expected = (close[-1] - close[-2]) / close[-2]
        features = extractor.extract(prices=df)
        assert abs(features["ret_1d"] - expected) < 1e-10

    def test_volume_zscore(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["volume_zscore_20"])
        # Z-score should be finite
        assert -10 < features["volume_zscore_20"] < 10

    def test_volume_ratio(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert features["volume_ratio"] > 0

    def test_volatility_computed(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["vol_21d"])
        assert not np.isnan(features["vol_63d"])
        assert features["vol_21d"] > 0
        assert features["vol_63d"] > 0

    def test_52w_features(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        # 300 bars > 252 bars, so 52-week features should exist
        assert not np.isnan(features["high_52w_pct"])
        assert 0 <= features["high_52w_pct"] <= 1.0

    def test_drawdown_from_high_negative_or_zero(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["drawdown_from_high"])
        assert features["drawdown_from_high"] <= 0.0

    def test_bollinger_bands(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["bb_pct_b"])
        assert not np.isnan(features["bb_width"])
        assert features["bb_width"] > 0

    def test_atr_computed(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["atr_14"])
        assert features["atr_14"] > 0

    def test_macd_computed(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["macd_signal"])

    def test_price_gap(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["price_gap"])

    def test_intraday_range(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["intraday_range"])
        assert features["intraday_range"] >= 0

    def test_up_days_ratio(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert 0.0 <= features["up_days_ratio_20"] <= 1.0

    def test_obv_slope(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert not np.isnan(features["obv_slope_20"])

    def test_williams_r(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert -100.0 <= features["williams_r_14"] <= 0.0

    def test_stochastic(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert 0.0 <= features["stochastic_k"] <= 100.0
        assert 0.0 <= features["stochastic_d"] <= 100.0

    def test_adv_20(self, extractor: EquitiesFeatureExtractor) -> None:
        df = _make_ohlcv(300)
        features = extractor.extract(prices=df)
        assert features["adv_20"] > 0

    def test_missing_column_returns_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        # DataFrame missing 'close' column
        df = pd.DataFrame({"open": [100], "high": [110], "low": [90], "volume": [1000]})
        features = extractor._technical_features(df, None)
        assert np.isnan(features["sma_20_ratio"])

    def test_single_row_returns_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        df = pd.DataFrame(
            {
                "open": [100.0],
                "high": [110.0],
                "low": [90.0],
                "close": [105.0],
                "volume": [1e6],
            }
        )
        features = extractor._technical_features(df, None)
        # < 2 bars, most features should be NaN
        assert np.isnan(features["sma_20_ratio"])

    def test_short_series_partial_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        # Only 15 bars: SMA 20 requires 20, so should be NaN
        df = _make_ohlcv(15)
        features = extractor.extract(prices=df)
        assert np.isnan(features["sma_20_ratio"])
        # But ret_1d should be fine with 15 bars
        assert not np.isnan(features["ret_1d"])


# ------------------------------------------------------------------ #
#  Fundamental features                                               #
# ------------------------------------------------------------------ #


class TestFundamentalFeatures:
    def test_with_valid_fundamentals(self, extractor: EquitiesFeatureExtractor) -> None:
        fundamentals = {
            "pe": 25.0,
            "forward_pe": 22.0,
            "pb": 5.0,
            "ps": 8.0,
            "ev_ebitda": 15.0,
            "roe": 0.35,
            "roa": 0.15,
            "roic": 0.20,
            "gross_margin": 0.42,
            "operating_margin": 0.30,
            "net_margin": 0.25,
            "revenue_growth_yoy": 0.08,
            "debt_to_equity": 1.2,
            "current_ratio": 1.5,
            "dividend_yield": 0.006,
        }
        features = extractor._fundamental_features(fundamentals)
        assert features["pe_ratio"] == 25.0
        assert features["pb_ratio"] == 5.0
        assert features["roe"] == 0.35
        assert features["gross_margin"] == 0.42

    def test_negative_pe_is_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._fundamental_features({"pe": -10.0})
        assert np.isnan(features["pe_ratio"])

    def test_none_fundamentals_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._fundamental_features(None)
        for key in ["pe_ratio", "roe", "debt_to_equity"]:
            assert np.isnan(features[key])

    def test_empty_dict_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._fundamental_features({})
        assert np.isnan(features["pe_ratio"])

    def test_earnings_surprise(self, extractor: EquitiesFeatureExtractor) -> None:
        fundamentals = {
            "earningsSurprises": [
                {"actualEarningResult": 0.05, "revenueBeat": True},
                {"actualEarningResult": 0.03, "revenueBeat": True},
                {"actualEarningResult": -0.01, "revenueBeat": False},
                {"actualEarningResult": 0.02, "revenueBeat": True},
            ],
        }
        features = extractor._fundamental_features(fundamentals)
        assert not np.isnan(features["earnings_surprise_avg"])
        assert features["revenue_beat_rate"] == 0.75  # 3/4 beat

    def test_earnings_surprise_streak(self, extractor: EquitiesFeatureExtractor) -> None:
        fundamentals = {
            "earningsSurprises": [
                {"actualEarningResult": 0.05},
                {"actualEarningResult": 0.03},
                {"actualEarningResult": 0.01},
            ],
        }
        features = extractor._fundamental_features(fundamentals)
        # Three consecutive positive surprises -> streak of 3
        assert features["earnings_surprise_streak"] == 3.0

    def test_margin_expansion(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._fundamental_features({"margin_expansion": 0.02})
        assert features["margin_expansion"] == 0.02

    def test_partial_fundamentals(self, extractor: EquitiesFeatureExtractor) -> None:
        # Only some fields present
        features = extractor._fundamental_features({"roe": 0.15})
        assert features["roe"] == 0.15
        assert np.isnan(features["pe_ratio"])

    def test_invalid_value_type(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._fundamental_features({"pe": "not_a_number"})
        assert np.isnan(features["pe_ratio"])


# ------------------------------------------------------------------ #
#  LLM features                                                       #
# ------------------------------------------------------------------ #


class TestLLMFeatures:
    def test_with_analysis_object(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        now = datetime.now(UTC)
        analysis = EquityAnalysis(
            management_quality=0.8,
            moat_durability=0.7,
            revenue_quality=0.6,
            growth_trajectory=0.75,
            risk_severity=0.2,
            accounting_red_flags=0.1,
            forward_guidance_confidence=0.65,
            competitive_position_delta=0.3,
            catalyst_present=True,
            catalyst_type="product_launch",
            sector_tailwind=0.6,
            valuation_attractiveness=0.55,
            overall_conviction=0.7,
            used_llm=True,
            analyzed_at=now.isoformat(),
        )
        features = extractor._llm_features(analysis, now)

        assert features["llm_management_quality"] == 0.8
        assert features["llm_moat_durability"] == 0.7
        assert features["llm_catalyst_present"] == 1.0
        assert features["llm_catalyst_type_encoded"] == 0.0  # product_launch
        assert features["llm_used_llm"] == 1.0
        assert features["llm_overall_conviction"] == 0.7

    def test_none_analysis_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._llm_features(None, None)
        assert np.isnan(features["llm_management_quality"])
        assert np.isnan(features["llm_used_llm"])

    def test_analysis_age_days(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        two_days_ago = datetime(2026, 1, 1, tzinfo=UTC)
        now = datetime(2026, 1, 3, tzinfo=UTC)
        analysis = EquityAnalysis(analyzed_at=two_days_ago.isoformat())
        features = extractor._llm_features(analysis, now)
        assert abs(features["llm_analysis_age_days"] - 2.0) < 0.01

    def test_catalyst_type_other(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        analysis = EquityAnalysis(catalyst_type="other")
        features = extractor._llm_features(analysis, None)
        assert features["llm_catalyst_type_encoded"] == 5.0

    def test_catalyst_type_m_and_a(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        analysis = EquityAnalysis(catalyst_type="M_and_A")
        features = extractor._llm_features(analysis, None)
        assert features["llm_catalyst_type_encoded"] == 1.0

    def test_catalyst_not_present(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        analysis = EquityAnalysis(catalyst_present=False)
        features = extractor._llm_features(analysis, None)
        assert features["llm_catalyst_present"] == 0.0


# ------------------------------------------------------------------ #
#  Insider features                                                   #
# ------------------------------------------------------------------ #


class TestInsiderFeatures:
    def test_with_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {
            "net_insider_buys_90d": 5,
            "insider_buy_ratio": 0.8,
            "officer_buy_count": 3,
            "director_buy_count": 2,
            "cluster_buy_flag": True,
            "total_buy_value": 500_000,
            "recency_days": 7,
        }
        features = extractor._insider_features(signals)
        assert features["insider_net_buys_90d"] == 5.0
        assert features["insider_buy_ratio"] == 0.8
        assert features["insider_officer_buys"] == 3.0
        assert features["insider_director_buys"] == 2.0
        assert features["insider_cluster_buy"] == 1.0
        assert features["insider_recency_days"] == 7.0

    def test_total_value_log_transformed(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {"total_buy_value": 1_000_000}
        features = extractor._insider_features(signals)
        expected = float(np.log(1_000_000.0 + 1.0))
        assert abs(features["insider_total_value"] - expected) < 1e-6

    def test_cluster_buy_false(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {"cluster_buy_flag": False}
        features = extractor._insider_features(signals)
        assert features["insider_cluster_buy"] == 0.0

    def test_none_signals_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._insider_features(None)
        assert np.isnan(features["insider_net_buys_90d"])
        assert np.isnan(features["insider_buy_ratio"])

    def test_empty_dict_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._insider_features({})
        assert np.isnan(features["insider_net_buys_90d"])


# ------------------------------------------------------------------ #
#  Macro features                                                     #
# ------------------------------------------------------------------ #


class TestMacroFeatures:
    def test_vix_feature(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        vix_df = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=300, freq="B", tz="UTC"),
                "value": np.random.RandomState(42).uniform(12, 35, 300),
            }
        )
        macro = {"VIXCLS": vix_df}
        features = extractor._macro_features(macro, as_of, None, None)
        assert not np.isnan(features["macro_vix"])
        assert not np.isnan(features["macro_vix_zscore"])

    def test_yield_curve(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        y10 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-01-14"], utc=True),
                "value": [4.2],
            }
        )
        y2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-01-14"], utc=True),
                "value": [4.0],
            }
        )
        macro = {"DGS10": y10, "DGS2": y2}
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_yield_curve"] - 0.2) < 1e-10

    def test_credit_spread(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        baa = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-01-14"], utc=True),
                "value": [5.5],
            }
        )
        aaa = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-01-14"], utc=True),
                "value": [4.8],
            }
        )
        macro = {"DBAA": baa, "DAAA": aaa}
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_credit_spread"] - 0.7) < 1e-10

    def test_sector_relative_strength(self, extractor: EquitiesFeatureExtractor) -> None:
        dates = pd.date_range("2025-11-01", periods=30, freq="B")
        sector = pd.DataFrame(
            {
                "date": dates,
                "close": np.linspace(100, 110, 30),  # +10% over period
            }
        )
        spy = pd.DataFrame(
            {
                "date": dates,
                "close": np.linspace(100, 105, 30),  # +5% over period
            }
        )
        as_of = datetime(2025, 12, 15, tzinfo=UTC)
        features = extractor._macro_features(None, as_of, sector, spy)
        assert not np.isnan(features["sector_relative_strength_21d"])
        # Sector outperformed SPY, so relative strength should be positive
        assert features["sector_relative_strength_21d"] > 0

    def test_none_macro_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._macro_features(None, None, None, None)
        assert np.isnan(features["macro_vix"])
        assert np.isnan(features["macro_yield_curve"])

    def test_new_macro_features_count(self, extractor: EquitiesFeatureExtractor) -> None:
        """Macro keys list should have 30 entries (14 original + 8 cross-domain + 8 crypto vol)."""
        features = extractor._macro_features(None, None, None, None)
        assert len(features) == 30


# ------------------------------------------------------------------ #
#  New FRED macro features (8)                                       #
# ------------------------------------------------------------------ #


def _make_fred_series(values: list[float], n: int = 100) -> pd.DataFrame:
    """Build a synthetic FRED series DataFrame."""
    dates = pd.date_range("2025-01-01", periods=n, freq="B", tz="UTC")
    if len(values) == 1:
        vals = [values[0]] * n
    else:
        vals = list(values) + [values[-1]] * max(0, n - len(values))
    return pd.DataFrame(
        {
            "timestamp": dates[: len(vals)],
            "value": vals[: len(dates)],
        }
    )


class TestNewMacroFREDFeatures:
    """Test the 8 new FRED-based macro features."""

    def test_real_rate(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        macro = {
            "DGS10": _make_fred_series([4.2]),
            "T10YIE": _make_fred_series([2.3]),
        }
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_real_rate"] - 1.9) < 1e-6

    def test_breakeven_10y(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        macro = {"T10YIE": _make_fred_series([2.5])}
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_breakeven_10y"] - 2.5) < 1e-6

    def test_breakeven_change(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        # 100 values: first 78 at 2.0, then 22 at 2.5 → change = 0.5
        vals = [2.0] * 78 + [2.5] * 22
        macro = {"T10YIE": _make_fred_series(vals)}
        features = extractor._macro_features(macro, as_of, None, None)
        assert not np.isnan(features["macro_breakeven_change"])

    def test_fed_funds(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        macro = {"DFF": _make_fred_series([5.33])}
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_fed_funds"] - 5.33) < 1e-6

    def test_rate_momentum(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        # 100 values: first 36 at 5.0, then 64 at 5.5 → change over 63 lookback
        vals = [5.0] * 36 + [5.5] * 64
        macro = {"DFF": _make_fred_series(vals)}
        features = extractor._macro_features(macro, as_of, None, None)
        assert not np.isnan(features["macro_rate_momentum"])

    def test_hy_spread(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        macro = {"BAMLH0A0HYM2": _make_fred_series([3.5])}
        features = extractor._macro_features(macro, as_of, None, None)
        assert abs(features["macro_hy_spread"] - 3.5) < 1e-6

    def test_icsa_4wk_avg(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        vals = [220000] * 96 + [230000, 240000, 250000, 260000]
        macro = {"ICSA": _make_fred_series(vals)}
        features = extractor._macro_features(macro, as_of, None, None)
        expected_avg = (230000 + 240000 + 250000 + 260000) / 4
        assert abs(features["macro_icsa_4wk_avg"] - expected_avg) < 1.0

    def test_icsa_change(self, extractor: EquitiesFeatureExtractor) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        vals = [220000] * 95 + [230000, 235000, 240000, 245000, 250000]
        macro = {"ICSA": _make_fred_series(vals)}
        features = extractor._macro_features(macro, as_of, None, None)
        assert not np.isnan(features["macro_icsa_change"])

    def test_all_new_nan_when_no_macro(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._macro_features(None, None, None, None)
        for key in [
            "macro_real_rate",
            "macro_breakeven_10y",
            "macro_breakeven_change",
            "macro_fed_funds",
            "macro_rate_momentum",
            "macro_hy_spread",
            "macro_icsa_4wk_avg",
            "macro_icsa_change",
        ]:
            assert np.isnan(features[key]), f"{key} should be NaN with no macro data"


class TestMacroHelperDelegates:
    """Test that _change_value and _rolling_mean delegate to MacroDataProvider."""

    def test_change_value_delegates(self) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        vals = [1.0] * 90 + [2.0] * 10
        macro = {"TEST": _make_fred_series(vals)}
        result = EquitiesFeatureExtractor._change_value(macro, "TEST", as_of, 10)
        assert result is not None
        assert abs(result - 1.0) < 1e-6

    def test_rolling_mean_delegates(self) -> None:
        as_of = datetime(2026, 1, 15, tzinfo=UTC)
        vals = [10.0, 20.0, 30.0, 40.0]
        macro = {"TEST": _make_fred_series(vals, n=4)}
        result = EquitiesFeatureExtractor._rolling_mean(macro, "TEST", as_of, 4)
        assert result is not None
        assert abs(result - 25.0) < 1e-6

    def test_change_value_none_on_missing(self) -> None:
        result = EquitiesFeatureExtractor._change_value(None, "X", None, 10)
        assert result is None

    def test_rolling_mean_none_on_missing(self) -> None:
        result = EquitiesFeatureExtractor._rolling_mean(None, "X", None, 4)
        assert result is None


# ------------------------------------------------------------------ #
#  Alternative features                                              #
# ------------------------------------------------------------------ #


class TestAlternativeFeatures:
    def test_none_signals_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._alternative_features(None, None, None, None, None)
        assert np.isnan(features["news_sentiment_avg_30d"])
        assert np.isnan(features["institutional_holders_change"])
        assert np.isnan(features["short_pct_float"])
        assert np.isnan(features["eps_revision_pct"])
        assert np.isnan(features["congress_net_buys_90d"])

    def test_news_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        news = {
            "news_sentiment_avg_30d": 0.6,
            "news_volume_zscore_30d": 1.2,
            "news_sentiment_momentum": 0.15,
        }
        features = extractor._alternative_features(news, None, None, None, None)
        assert features["news_sentiment_avg_30d"] == 0.6
        assert features["news_volume_zscore_30d"] == 1.2
        assert features["news_sentiment_momentum"] == 0.15

    def test_institutional_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        inst = {
            "institutional_holders_change": 5.0,
            "institutional_shares_change": 0.03,
            "institutional_concentration": 0.15,
            "institutional_ownership_pct": 0.72,
        }
        features = extractor._alternative_features(None, inst, None, None, None)
        assert features["institutional_holders_change"] == 5.0
        assert features["institutional_shares_change"] == 0.03
        assert features["institutional_concentration"] == 0.15
        assert features["institutional_ownership_pct"] == 0.72

    def test_short_interest_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        short = {
            "short_pct_float": 8.5,
            "short_change_30d": 1.2,
            "days_to_cover": 3.5,
        }
        features = extractor._alternative_features(None, None, short, None, None)
        assert features["short_pct_float"] == 8.5
        assert features["short_change_30d"] == 1.2
        assert features["days_to_cover"] == 3.5

    def test_eps_revision(self, extractor: EquitiesFeatureExtractor) -> None:
        est = {"eps_revision_pct": -0.05}
        features = extractor._alternative_features(None, None, None, est, None)
        assert features["eps_revision_pct"] == -0.05

    def test_congressional_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        cong = {
            "congress_net_buys_90d": 3,
            "congress_buyer_count": 2,
            "congress_bipartisan_flag": 1.0,
        }
        features = extractor._alternative_features(None, None, None, None, cong)
        assert features["congress_net_buys_90d"] == 3.0
        assert features["congress_buyer_count"] == 2.0
        assert features["congress_bipartisan_flag"] == 1.0

    def test_all_signals_combined(self, extractor: EquitiesFeatureExtractor) -> None:
        news = {"news_sentiment_avg_30d": 0.5}
        inst = {"institutional_ownership_pct": 0.8}
        short = {"short_pct_float": 4.0}
        est = {"eps_revision_pct": 0.02}
        cong = {"congress_net_buys_90d": 1}
        features = extractor._alternative_features(news, inst, short, est, cong)
        assert features["news_sentiment_avg_30d"] == 0.5
        assert features["institutional_ownership_pct"] == 0.8
        assert features["short_pct_float"] == 4.0
        assert features["eps_revision_pct"] == 0.02
        assert features["congress_net_buys_90d"] == 1.0

    def test_correct_count(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._alternative_features(None, None, None, None, None)
        assert len(features) == 14


# ------------------------------------------------------------------ #
#  Options flow features                                             #
# ------------------------------------------------------------------ #


class TestOptionsFeatures:
    def test_none_flow_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._options_features(None)
        assert np.isnan(features["options_put_call_ratio"])
        assert np.isnan(features["options_iv_percentile"])
        assert np.isnan(features["options_unusual_volume"])
        assert np.isnan(features["options_volume_ratio"])

    def test_empty_flow_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._options_features({})
        assert np.isnan(features["options_put_call_ratio"])

    def test_with_data(self, extractor: EquitiesFeatureExtractor) -> None:
        flow = {
            "options_put_call_ratio": 1.3,
            "options_iv_percentile": 0.75,
            "options_unusual_volume": 1.0,
            "options_volume_ratio": 2500.0,
        }
        features = extractor._options_features(flow)
        assert features["options_put_call_ratio"] == 1.3
        assert features["options_iv_percentile"] == 0.75
        assert features["options_unusual_volume"] == 1.0
        assert features["options_volume_ratio"] == 2500.0

    def test_partial_data(self, extractor: EquitiesFeatureExtractor) -> None:
        flow = {"options_put_call_ratio": 0.8}
        features = extractor._options_features(flow)
        assert features["options_put_call_ratio"] == 0.8
        assert np.isnan(features["options_iv_percentile"])

    def test_correct_count(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._options_features(None)
        assert len(features) == 4


# ------------------------------------------------------------------ #
#  Full extract with all data                                         #
# ------------------------------------------------------------------ #


class TestFullExtract:
    def test_with_all_data(self, extractor: EquitiesFeatureExtractor) -> None:
        from sibyl.domains.equities.analysis_cache import EquityAnalysis

        now = datetime(2026, 1, 15, tzinfo=UTC)
        prices = _make_ohlcv(300)
        fundamentals = {
            "pe": 20.0,
            "roe": 0.3,
            "gross_margin": 0.4,
        }
        analysis = EquityAnalysis(
            management_quality=0.7,
            moat_durability=0.6,
            used_llm=True,
            analyzed_at=now.isoformat(),
        )
        insider = {
            "net_insider_buys_90d": 3,
            "insider_buy_ratio": 0.75,
        }

        news = {"news_sentiment_avg_30d": 0.4}
        inst = {"institutional_ownership_pct": 0.65}
        short = {"short_pct_float": 5.0}
        est = {"eps_revision_pct": 0.01}
        cong = {"congress_net_buys_90d": 2}
        opt = {"options_put_call_ratio": 1.1}

        features = extractor.extract(
            prices=prices,
            fundamentals=fundamentals,
            llm_analysis=analysis,
            insider_signals=insider,
            as_of=now,
            news_signals=news,
            institutional_signals=inst,
            short_interest_signals=short,
            estimates_data=est,
            congressional_signals=cong,
            options_flow=opt,
        )
        # Technical, fundamental, LLM, and insider features should be populated
        assert not np.isnan(features["sma_20_ratio"])
        assert not np.isnan(features["pe_ratio"])
        assert not np.isnan(features["llm_management_quality"])
        assert not np.isnan(features["insider_net_buys_90d"])
        # Alternative and options features should be populated
        assert features["news_sentiment_avg_30d"] == 0.4
        assert features["institutional_ownership_pct"] == 0.65
        assert features["short_pct_float"] == 5.0
        assert features["options_put_call_ratio"] == 1.1
        assert features["congress_net_buys_90d"] == 2.0

    def test_partial_data_no_crash(self, extractor: EquitiesFeatureExtractor) -> None:
        # Only prices, everything else missing
        features = extractor.extract(prices=_make_ohlcv(300))
        assert not np.isnan(features["sma_20_ratio"])
        # Fundamental features should be NaN
        assert np.isnan(features["pe_ratio"])
        # LLM features should be NaN
        assert np.isnan(features["llm_management_quality"])


# ------------------------------------------------------------------ #
#  Static helper methods                                              #
# ------------------------------------------------------------------ #


class TestHelpers:
    def test_sma(self) -> None:
        arr = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        assert EquitiesFeatureExtractor._sma(arr, 5) == 3.0

    def test_sma_insufficient_data(self) -> None:
        arr = np.array([1.0, 2.0])
        assert EquitiesFeatureExtractor._sma(arr, 5) is None

    def test_rsi_all_up(self) -> None:
        arr = np.arange(1.0, 30.0)
        rsi = EquitiesFeatureExtractor._rsi(arr, 14)
        assert rsi is not None
        assert rsi == 100.0  # All gains, no losses

    def test_rsi_insufficient(self) -> None:
        arr = np.array([1.0, 2.0])
        assert EquitiesFeatureExtractor._rsi(arr, 14) is None

    def test_consecutive_direction_up(self) -> None:
        close = np.array([1.0, 2.0, 3.0, 4.0])
        assert EquitiesFeatureExtractor._consecutive_direction(close) == 3

    def test_consecutive_direction_down(self) -> None:
        close = np.array([4.0, 3.0, 2.0, 1.0])
        assert EquitiesFeatureExtractor._consecutive_direction(close) == -3

    def test_consecutive_direction_mixed(self) -> None:
        close = np.array([1.0, 2.0, 1.5, 2.5, 3.0])
        assert EquitiesFeatureExtractor._consecutive_direction(close) == 2

    def test_williams_r_at_high(self) -> None:
        high = np.array([100.0, 110.0, 120.0])
        low = np.array([90.0, 95.0, 100.0])
        close = np.array([95.0, 105.0, 120.0])  # Close at highest high
        wr = EquitiesFeatureExtractor._williams_r(high, low, close, 3)
        assert wr is not None
        assert wr == 0.0  # Close at highest = Williams %R of 0

    def test_williams_r_at_low(self) -> None:
        high = np.array([100.0, 110.0, 120.0])
        low = np.array([90.0, 95.0, 100.0])
        close = np.array([95.0, 105.0, 90.0])  # Close at lowest low
        wr = EquitiesFeatureExtractor._williams_r(high, low, close, 3)
        assert wr is not None
        assert wr == -100.0


# ------------------------------------------------------------------ #
#  Price target features                                              #
# ------------------------------------------------------------------ #


class TestPriceTargetFeatures:
    def test_none_data_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._price_target_features(None)
        assert np.isnan(features["analyst_target_upside"])
        assert np.isnan(features["analyst_count"])

    def test_empty_data_all_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._price_target_features({})
        assert np.isnan(features["analyst_target_upside"])
        assert np.isnan(features["analyst_count"])

    def test_analyst_count(self, extractor: EquitiesFeatureExtractor) -> None:
        data = {"analyst_count": 15}
        features = extractor._price_target_features(data)
        assert features["analyst_count"] == 15.0
        assert np.isnan(features["analyst_target_upside"])  # No prices

    def test_upside_with_prices(self, extractor: EquitiesFeatureExtractor) -> None:
        data = {"avg_target": 200.0, "analyst_count": 10}
        prices = _make_ohlcv(50)
        # Get the last close price to compute expected upside
        last_close = float(prices.sort_values("date")["close"].iloc[-1])
        expected_upside = (200.0 - last_close) / last_close

        features = extractor._price_target_features(data, prices=prices)
        assert features["analyst_count"] == 10.0
        assert abs(features["analyst_target_upside"] - expected_upside) < 1e-10

    def test_upside_without_prices(self, extractor: EquitiesFeatureExtractor) -> None:
        data = {"avg_target": 200.0, "analyst_count": 10}
        features = extractor._price_target_features(data)
        assert np.isnan(features["analyst_target_upside"])  # No prices to compute

    def test_correct_count(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._price_target_features(None)
        assert len(features) == 2

    def test_extract_includes_price_targets(self, extractor: EquitiesFeatureExtractor) -> None:
        prices = _make_ohlcv(50)
        pt_data = {"avg_target": 200.0, "analyst_count": 12}
        features = extractor.extract(prices=prices, price_target_data=pt_data)
        assert features["analyst_count"] == 12.0
        assert not np.isnan(features["analyst_target_upside"])


# ------------------------------------------------------------------ #
#  Interaction features                                                #
# ------------------------------------------------------------------ #


class TestInteractionFeatures:
    def test_correct_count(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features({})
        assert len(features) == 7

    def test_all_nan_when_missing(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features({})
        assert all(np.isnan(v) for v in features.values())

    def test_momentum_vix_interaction(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features(
            {
                "ret_3m": 0.10,
                "macro_vix_zscore": 2.0,
            }
        )
        assert abs(features["momentum_vix_interaction"] - 0.20) < 1e-10

    def test_value_yield_interaction(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features(
            {
                "pe_ratio": 20.0,
                "macro_yield_curve": 1.5,
            }
        )
        assert abs(features["value_yield_interaction"] - (1.0 / 20.0) * 1.5) < 1e-10

    def test_quality_spread_interaction(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features(
            {
                "roe": 0.25,
                "macro_hy_spread": 4.0,
            }
        )
        assert abs(features["quality_spread_interaction"] - 1.0) < 1e-10

    def test_leverage_rate_interaction(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor._interaction_features(
            {
                "debt_to_equity": 1.5,
                "macro_rate_momentum": -0.10,
            }
        )
        assert abs(features["leverage_rate_interaction"] - (-0.15)) < 1e-10

    def test_value_yield_skips_zero_pe(self, extractor: EquitiesFeatureExtractor) -> None:
        """PE of 0 would cause division by zero — should return NaN."""
        features = extractor._interaction_features(
            {
                "pe_ratio": 0.0,
                "macro_yield_curve": 1.5,
            }
        )
        assert np.isnan(features["value_yield_interaction"])


# ------------------------------------------------------------------ #
#  Fundamental features with snake_case keys (training pipeline)      #
# ------------------------------------------------------------------ #


class TestFundamentalSnakeCaseKeys:
    """Verify the extractor works with snake_case keys from ingestion store."""

    def test_all_snake_case_keys(self, extractor: EquitiesFeatureExtractor) -> None:
        fund = {
            "pe": 28.5,
            "forward_pe": 24.0,
            "pb": 4.2,
            "ps": 7.1,
            "ev_ebitda": 16.5,
            "roe": 0.30,
            "roa": 0.12,
            "roic": 0.25,
            "gross_margin": 0.45,
            "operating_margin": 0.32,
            "net_margin": 0.26,
            "revenue_growth_yoy": 0.08,
            "earnings_growth_yoy": 0.12,
            "debt_to_equity": 1.1,
            "current_ratio": 1.4,
            "fcf_yield": 0.04,  # actual yield from key_metrics; fcf_per_share is raw per-share
            "dividend_yield": 0.006,
            "payout_ratio": 0.15,
            "revenue_per_share": 24.5,
            "book_value_per_share": 4.0,
            "margin_expansion": 0.02,
        }
        features = extractor._fundamental_features(fund)
        assert features["pe_ratio"] == 28.5
        assert features["pe_forward"] == 24.0
        assert features["pb_ratio"] == 4.2
        assert features["ps_ratio"] == 7.1
        assert features["ev_ebitda"] == 16.5
        assert features["roic"] == 0.25
        assert features["gross_margin"] == 0.45
        assert features["revenue_growth_yoy"] == 0.08
        assert features["fcf_yield"] == 0.04
        assert features["revenue_per_share"] == 24.5
        assert features["book_value_per_share"] == 4.0
        assert features["margin_expansion"] == 0.02

    def test_direct_earnings_signals(self, extractor: EquitiesFeatureExtractor) -> None:
        """Test direct keys from EarningsFetcher.compute_earnings_signals()."""
        fund = {
            "earnings_surprise_avg": 0.05,
            "earnings_surprise_streak": 3.0,
            "revenue_beat_rate": 0.75,
        }
        features = extractor._fundamental_features(fund)
        assert features["earnings_surprise_avg"] == 0.05
        assert features["earnings_surprise_streak"] == 3.0
        assert features["revenue_beat_rate"] == 0.75


# ------------------------------------------------------------------ #
#  Valuation history features                                         #
# ------------------------------------------------------------------ #


class TestValuationHistoryFeatures:
    def test_none_input_all_nan(self) -> None:
        result = EquitiesFeatureExtractor._valuation_history_features(None)
        for key, val in result.items():
            assert np.isnan(val), f"{key} should be NaN for None input"

    def test_less_than_2_records_all_nan(self) -> None:
        result = EquitiesFeatureExtractor._valuation_history_features([{"pe": 20.0, "pb": 3.0}])
        for key, val in result.items():
            assert np.isnan(val), f"{key} should be NaN with only 1 record"

    def test_pe_vs_5y_avg_computed(self) -> None:
        """4+ records with valid PE computes pe_vs_5y_avg = current / mean."""
        history = [
            {"pe": 10.0},
            {"pe": 20.0},
            {"pe": 30.0},
            {"pe": 40.0},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        # mean = (10 + 20 + 30 + 40) / 4 = 25.0, current = 40.0
        expected = 40.0 / 25.0
        assert abs(result["pe_vs_5y_avg"] - expected) < 1e-10

    def test_fcf_yield_zero_preserved(self) -> None:
        """FCF yield is NOT in _EXCLUDE_ZERO, so zero values are preserved."""
        history = [
            {"fcf_yield": 0.0},
            {"fcf_yield": 0.0},
            {"fcf_yield": 0.04},
            {"fcf_yield": 0.06},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        # mean = (0.0 + 0.0 + 0.04 + 0.06) / 4 = 0.025, current = 0.06
        expected = 0.06 / 0.025
        assert abs(result["fcf_yield_vs_5y_avg"] - expected) < 1e-10

    def test_margin_mean_reversion_is_zscore(self) -> None:
        """margin_mean_reversion = (current - trail_mean) / trail_std."""
        history = [
            {"operating_margin": 0.10},
            {"operating_margin": 0.20},
            {"operating_margin": 0.30},
            {"operating_margin": 0.40},
            {"operating_margin": 0.50},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        # trail = [0.10, 0.20, 0.30, 0.40], current = 0.50
        trail = [0.10, 0.20, 0.30, 0.40]
        trail_mean = float(np.mean(trail))
        trail_std = float(np.std(trail, ddof=1))
        expected = (0.50 - trail_mean) / trail_std
        assert abs(result["margin_mean_reversion"] - expected) < 1e-10

    def test_roic_stability_is_cv(self) -> None:
        """roic_stability = std(roic, ddof=1) / mean(roic) (coefficient of variation)."""
        history = [
            {"roic": 0.10},
            {"roic": 0.12},
            {"roic": 0.14},
            {"roic": 0.16},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        vals = [0.10, 0.12, 0.14, 0.16]
        expected = float(np.std(vals, ddof=1)) / float(np.mean(vals))
        assert abs(result["roic_stability"] - expected) < 1e-10

    def test_less_than_4_valid_for_metric_returns_nan(self) -> None:
        """If a specific metric has < 4 valid values, that feature is NaN."""
        # PE has zeros excluded, so only 2 valid values here (zero excluded for pe)
        history = [
            {"pe": 0.0, "operating_margin": 0.30},
            {"pe": 0.0, "operating_margin": 0.35},
            {"pe": 15.0, "operating_margin": 0.32},
            {"pe": 20.0, "operating_margin": 0.28},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        # PE: only 2 non-zero values -> NaN
        assert np.isnan(result["pe_vs_5y_avg"])
        # operating_margin: 4 valid values -> should be computed
        assert not np.isnan(result["margin_mean_reversion"])

    def test_empty_list_all_nan(self) -> None:
        result = EquitiesFeatureExtractor._valuation_history_features([])
        for key, val in result.items():
            assert np.isnan(val), f"{key} should be NaN for empty list"

    def test_pe_zero_excluded(self) -> None:
        """PE is in _EXCLUDE_ZERO, so zero PE values are dropped."""
        history = [
            {"pe": 0.0},
            {"pe": 0.0},
            {"pe": 0.0},
            {"pe": 10.0},
            {"pe": 20.0},
            {"pe": 30.0},
            {"pe": 40.0},
        ]
        result = EquitiesFeatureExtractor._valuation_history_features(history)
        # Only 4 non-zero: [10, 20, 30, 40], mean=25, current=40
        expected = 40.0 / 25.0
        assert abs(result["pe_vs_5y_avg"] - expected) < 1e-10


# ============================================================================
# Pillar 4 altdata signal injection
# ============================================================================


class TestAltdataKeyHelpers:
    def test_bls_keys_count(self) -> None:
        assert len(_bls_employment_keys()) == 5

    def test_ais_keys_count(self) -> None:
        assert len(_ais_shipping_keys()) == 3

    def test_uspto_keys_count(self) -> None:
        assert len(_uspto_patents_keys()) == 3

    def test_no_collisions_across_groups(self) -> None:
        all_keys = (
            set(_bls_employment_keys()) | set(_ais_shipping_keys()) | set(_uspto_patents_keys())
        )
        # All names distinct (no repeats across the 3 groups).
        assert len(all_keys) == 5 + 3 + 3

    def test_all_prefixed_with_source(self) -> None:
        for k in _bls_employment_keys():
            assert k.startswith("bls_")
        for k in _ais_shipping_keys():
            assert k.startswith("ais_")
        for k in _uspto_patents_keys():
            assert k.startswith("uspto_")


class TestAltdataSignalInjection:
    def test_no_signals_yields_nan(self, extractor: EquitiesFeatureExtractor) -> None:
        features = extractor.extract()
        for k in _bls_employment_keys():
            assert np.isnan(features[k])
        for k in _ais_shipping_keys():
            assert np.isnan(features[k])
        for k in _uspto_patents_keys():
            assert np.isnan(features[k])

    def test_bls_signals_populate_features(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {
            "bls_jolts_quits_rate": 3.4,
            "bls_jolts_openings_yoy_pct": -0.05,
            "bls_ces_manufacturing_yoy_pct": 0.012,
            "bls_ces_total_nonfarm_mom_pct": 0.002,
            "bls_unrate_prime_age_delta": 0.001,
        }
        features = extractor.extract(bls_employment_signals=signals)
        assert features["bls_jolts_quits_rate"] == pytest.approx(3.4)
        assert features["bls_unrate_prime_age_delta"] == pytest.approx(0.001)
        # AIS / USPTO untouched
        assert np.isnan(features["ais_total_vessel_count"])
        assert np.isnan(features["uspto_total_grants_90d"])

    def test_ais_signals_populate_features(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {
            "ais_total_vessel_count": 480,
            "ais_median_dwell_hours": 28.5,
            "ais_avg_container_backlog_pct": 0.12,
        }
        features = extractor.extract(ais_shipping_signals=signals)
        assert features["ais_total_vessel_count"] == 480
        assert features["ais_avg_container_backlog_pct"] == pytest.approx(0.12)

    def test_uspto_signals_populate_features(self, extractor: EquitiesFeatureExtractor) -> None:
        signals = {
            "uspto_total_grants_90d": 250.0,
            "uspto_mean_citations": 4.2,
            "uspto_median_grant_age_days": 45.0,
        }
        features = extractor.extract(uspto_patents_signals=signals)
        assert features["uspto_total_grants_90d"] == 250.0
        assert features["uspto_mean_citations"] == pytest.approx(4.2)

    def test_all_three_signals_populate_features(self, extractor: EquitiesFeatureExtractor) -> None:
        bls = {"bls_jolts_quits_rate": 3.4}
        ais = {"ais_total_vessel_count": 480}
        uspto = {"uspto_total_grants_90d": 250.0}
        features = extractor.extract(
            bls_employment_signals=bls,
            ais_shipping_signals=ais,
            uspto_patents_signals=uspto,
        )
        # All three populated
        assert features["bls_jolts_quits_rate"] == pytest.approx(3.4)
        assert features["ais_total_vessel_count"] == 480
        assert features["uspto_total_grants_90d"] == 250.0
        # Other altdata keys still NaN (only one key per group provided)
        assert np.isnan(features["bls_unrate_prime_age_delta"])

    def test_unknown_signal_key_ignored(self, extractor: EquitiesFeatureExtractor) -> None:
        # Caller sends a key that's not in our catalog; extractor
        # silently uses NaN for the canonical keys, never adds garbage.
        features = extractor.extract(bls_employment_signals={"bls_garbage_field": 99.0})
        # Garbage key is not surfaced
        assert "bls_garbage_field" not in features
        # All canonical keys still NaN
        for k in _bls_employment_keys():
            assert np.isnan(features[k])
