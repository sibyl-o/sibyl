"""Tests for SectorETFFeatureExtractor."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.sector_extractor import (
    SECTOR_ETFS,
    SectorETFFeatureExtractor,
)


# ------------------------------------------------------------------ #
#  Helpers                                                             #
# ------------------------------------------------------------------ #


def _make_price_df(n: int = 300, base: float = 100.0, seed: int = 42) -> pd.DataFrame:
    """Create a synthetic OHLCV DataFrame."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
    close = base + np.cumsum(rng.standard_normal(n) * 0.5)
    close = np.maximum(close, 1.0)  # prevent negative prices
    return pd.DataFrame(
        {
            "date": dates,
            "open": close * (1.0 + rng.uniform(-0.01, 0.01, n)),
            "high": close * (1.0 + rng.uniform(0.0, 0.02, n)),
            "low": close * (1.0 - rng.uniform(0.0, 0.02, n)),
            "close": close,
            "volume": rng.uniform(1e6, 5e6, n),
        }
    )


def _make_etf_prices(n: int = 300) -> dict[str, pd.DataFrame]:
    """Create price DataFrames for all 11 sector ETFs."""
    return {
        etf: _make_price_df(n=n, base=100 + i * 10, seed=42 + i)
        for i, etf in enumerate(SECTOR_ETFS)
    }


def _make_spy_prices(n: int = 300) -> pd.DataFrame:
    return _make_price_df(n=n, base=450.0, seed=99)


# ------------------------------------------------------------------ #
#  Feature names                                                       #
# ------------------------------------------------------------------ #


class TestFeatureNames:
    def test_returns_40_features(self) -> None:
        names = SectorETFFeatureExtractor.feature_names()
        assert len(names) == 40

    def test_no_duplicates(self) -> None:
        names = SectorETFFeatureExtractor.feature_names()
        assert len(names) == len(set(names))

    def test_groups_present(self) -> None:
        names = set(SectorETFFeatureExtractor.feature_names())
        # Momentum
        assert "ret_21d" in names
        assert "composite_momentum_rank" in names
        # Technical
        assert "rsi_14" in names
        assert "macd_signal" in names
        # Relative strength
        assert "relative_strength_vs_spy_21d" in names
        assert "spy_absolute_momentum_252d" in names
        # Macro
        assert "macro_vix" in names
        assert "macro_yield_curve" in names
        # Cross-domain
        assert "econ_regime_hawkish_prob" in names
        assert "vix_term_structure" in names


# ------------------------------------------------------------------ #
#  Extract (full pipeline)                                             #
# ------------------------------------------------------------------ #


class TestExtract:
    def test_returns_all_feature_names(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        expected_names = set(SectorETFFeatureExtractor.feature_names())
        actual_names = set(features.keys())
        assert expected_names == actual_names

    def test_all_values_are_float(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        for name, val in features.items():
            assert isinstance(val, float), f"{name} is {type(val)}, expected float"

    def test_different_etfs_produce_different_features(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        f_xlk = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )
        f_xle = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLE",
            as_of=as_of,
        )

        # Different ETFs should have different momentum values
        assert f_xlk["ret_21d"] != f_xle["ret_21d"]

    def test_works_without_macro(self) -> None:
        """Macro features should be NaN when no macro data provided."""
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            macro=None,
            as_of=as_of,
        )

        assert np.isnan(features["macro_vix"])
        assert np.isnan(features["macro_yield_curve"])
        # Non-macro features should still work
        assert not np.isnan(features["ret_21d"])


# ------------------------------------------------------------------ #
#  Momentum features                                                   #
# ------------------------------------------------------------------ #


class TestMomentumFeatures:
    def test_rank_is_between_0_and_1(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        for name in ["ret_21d_rank", "ret_63d_rank", "ret_126d_rank", "ret_252d_rank"]:
            val = features[name]
            if not np.isnan(val):
                assert 0.0 <= val <= 1.0, f"{name}={val} not in [0, 1]"

    def test_composite_momentum_formula(self) -> None:
        """composite = 0.5 * 252d + 0.3 * 126d + 0.2 * 63d."""
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        r252 = features["ret_252d"]
        r126 = features["ret_126d"]
        r63 = features["ret_63d"]
        expected = 0.5 * r252 + 0.3 * r126 + 0.2 * r63

        assert abs(features["composite_momentum"] - expected) < 1e-10

    def test_momentum_breadth_range(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        breadth = features["momentum_breadth"]
        if not np.isnan(breadth):
            assert 0.0 <= breadth <= 1.0

    def test_short_data_produces_nan(self) -> None:
        """ETFs with < 252 bars should produce NaN for 252d features."""
        extractor = SectorETFFeatureExtractor()
        # Only 50 bars — not enough for 252d lookback
        etf_prices = _make_etf_prices(n=50)
        spy = _make_spy_prices(n=50)
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        assert np.isnan(features["ret_252d"])
        assert np.isnan(features["ret_126d"])


# ------------------------------------------------------------------ #
#  Technical features                                                  #
# ------------------------------------------------------------------ #


class TestTechnicalFeatures:
    def test_rsi_range(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        rsi = features["rsi_14"]
        if not np.isnan(rsi):
            assert 0.0 <= rsi <= 100.0

    def test_vol_21d_positive(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        vol = features["vol_21d"]
        if not np.isnan(vol):
            assert vol > 0

    def test_drawdown_from_high_negative(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        dd = features["drawdown_from_high"]
        if not np.isnan(dd):
            assert dd <= 0.0  # Always at or below high


# ------------------------------------------------------------------ #
#  Relative strength features                                          #
# ------------------------------------------------------------------ #


class TestRelativeStrengthFeatures:
    def test_relative_strength_vs_spy(self) -> None:
        """relative_strength = ETF_return - SPY_return."""
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        rs = features["relative_strength_vs_spy_21d"]
        if not np.isnan(rs):
            # It's etf_ret - spy_ret, so should be a reasonable number
            assert abs(rs) < 1.0  # Within 100% difference

    def test_spy_absolute_momentum(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        # SPY absolute momentum is same regardless of which ETF
        f_xlf = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLF",
            as_of=as_of,
        )

        assert features["spy_absolute_momentum_252d"] == f_xlf["spy_absolute_momentum_252d"]


# ------------------------------------------------------------------ #
#  Cross-sectional rank helper                                         #
# ------------------------------------------------------------------ #


class TestRankAcross:
    def test_best_gets_rank_1(self) -> None:
        values = {"A": 0.1, "B": 0.2, "C": 0.3}
        rank = SectorETFFeatureExtractor._rank_across(values, "C")
        assert rank == 1.0  # Best

    def test_worst_gets_rank_0(self) -> None:
        values = {"A": 0.1, "B": 0.2, "C": 0.3}
        rank = SectorETFFeatureExtractor._rank_across(values, "A")
        assert rank == 0.0  # Worst

    def test_middle_gets_rank_0_5(self) -> None:
        values = {"A": 0.1, "B": 0.2, "C": 0.3}
        rank = SectorETFFeatureExtractor._rank_across(values, "B")
        assert rank == 0.5

    def test_single_value_gets_0_5(self) -> None:
        values = {"A": 0.1}
        rank = SectorETFFeatureExtractor._rank_across(values, "A")
        assert rank == 0.5

    def test_nan_values_excluded(self) -> None:
        values = {"A": 0.1, "B": float("nan"), "C": 0.3}
        rank = SectorETFFeatureExtractor._rank_across(values, "A")
        assert rank == 0.0  # A is worst of {A, C}

    def test_missing_key_returns_nan(self) -> None:
        values = {"A": 0.1, "B": 0.2}
        rank = SectorETFFeatureExtractor._rank_across(values, "C")
        assert np.isnan(rank)


# ------------------------------------------------------------------ #
#  Cross-domain features                                               #
# ------------------------------------------------------------------ #


class TestCrossDomainFeatures:
    def test_hawkish_prob_from_signals(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
            cross_domain_signals={"regime": {"hawkish_prob": 0.75}},
        )

        assert features["econ_regime_hawkish_prob"] == 0.75

    def test_hawkish_prob_nan_without_signals(self) -> None:
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices()
        spy = _make_spy_prices()
        as_of = etf_prices["XLK"]["date"].iloc[-1]

        features = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=as_of,
        )

        assert np.isnan(features["econ_regime_hawkish_prob"])


# ------------------------------------------------------------------ #
#  Point-in-time filtering                                             #
# ------------------------------------------------------------------ #


class TestPointInTime:
    def test_as_of_filters_future_data(self) -> None:
        """Features computed at midpoint should not use later prices."""
        extractor = SectorETFFeatureExtractor()
        etf_prices = _make_etf_prices(n=300)
        spy = _make_spy_prices(n=300)

        # Mid-series as_of
        midpoint = etf_prices["XLK"]["date"].iloc[150]
        features_mid = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=midpoint,
        )

        # End of series
        endpoint = etf_prices["XLK"]["date"].iloc[-1]
        features_end = extractor.extract(
            etf_prices=etf_prices,
            spy_prices=spy,
            target_etf="XLK",
            as_of=endpoint,
        )

        # Different as_of should produce different features
        assert features_mid["ret_21d"] != features_end["ret_21d"]
