"""Tests for fundamental-momentum interaction feature calculator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.fundamental_momentum import (
    FMInteractionResult,
    FundamentalMomentumCalculator,
    FundamentalMomentumConfig,
)


# ---------------------------------------------------------------------------
# TestFundamentalMomentumConfig
# ---------------------------------------------------------------------------
class TestFundamentalMomentumConfig:
    def test_defaults(self):
        cfg = FundamentalMomentumConfig()
        assert cfg.momentum_windows == (21, 63, 126, 252)
        assert cfg.fundamental_ratios == ("pe", "pb", "roe", "dividend_yield")
        assert cfg.z_score_lookback == 252
        assert cfg.interaction_method == "product"

    def test_custom_values(self):
        cfg = FundamentalMomentumConfig(
            momentum_windows=(5, 10),
            fundamental_ratios=("pe", "roe"),
            z_score_lookback=60,
            interaction_method="ratio",
        )
        assert cfg.momentum_windows == (5, 10)
        assert cfg.fundamental_ratios == ("pe", "roe")
        assert cfg.z_score_lookback == 60
        assert cfg.interaction_method == "ratio"

    def test_frozen(self):
        cfg = FundamentalMomentumConfig()
        with pytest.raises(AttributeError):
            cfg.z_score_lookback = 100


# ---------------------------------------------------------------------------
# TestFMInteractionResult
# ---------------------------------------------------------------------------
class TestFMInteractionResult:
    def test_creation(self):
        result = FMInteractionResult(
            ticker="AAPL",
            date="2025-06-15",
            interactions={"pe_x_mom_21": 0.5, "pb_x_mom_63": -0.3},
            value_momentum_spread=1.2,
            n_valid_features=2,
        )
        assert result.ticker == "AAPL"
        assert result.date == "2025-06-15"
        assert len(result.interactions) == 2
        assert result.value_momentum_spread == 1.2
        assert result.n_valid_features == 2

    def test_mutable(self):
        result = FMInteractionResult(
            ticker="MSFT",
            date="2025-01-01",
            interactions={},
            value_momentum_spread=0.0,
            n_valid_features=0,
        )
        result.n_valid_features = 5
        assert result.n_valid_features == 5


# ---------------------------------------------------------------------------
# TestZScoreNormalize
# ---------------------------------------------------------------------------
class TestZScoreNormalize:
    def test_standard_normalization(self):
        calc = FundamentalMomentumCalculator()
        values = np.array([10.0, 20.0, 30.0, 40.0, 50.0])
        z = calc.z_score_normalize(values)
        assert z.mean() == pytest.approx(0.0, abs=1e-10)
        assert z.std(ddof=0) == pytest.approx(1.0, abs=1e-10)

    def test_single_element(self):
        calc = FundamentalMomentumCalculator()
        z = calc.z_score_normalize(np.array([42.0]))
        assert z[0] == pytest.approx(0.0)

    def test_zero_std(self):
        calc = FundamentalMomentumCalculator()
        z = calc.z_score_normalize(np.array([5.0, 5.0, 5.0]))
        np.testing.assert_array_equal(z, [0.0, 0.0, 0.0])

    def test_nan_propagation(self):
        calc = FundamentalMomentumCalculator()
        values = np.array([1.0, 2.0, np.nan, 4.0, 5.0])
        z = calc.z_score_normalize(values)
        assert np.isnan(z[2])
        # Non-NaN values should still be normalized
        valid_z = z[~np.isnan(z)]
        assert len(valid_z) == 4

    def test_empty_array(self):
        calc = FundamentalMomentumCalculator()
        z = calc.z_score_normalize(np.array([]))
        assert len(z) == 0


# ---------------------------------------------------------------------------
# TestComputeInteractions — Product
# ---------------------------------------------------------------------------
class TestComputeInteractionsProduct:
    def test_basic_product(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21,),
                interaction_method="product",
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": 1.5},
            momentum={"mom_21": 2.0},
        )
        assert result["pe_x_mom_21"] == pytest.approx(3.0)

    def test_negative_product(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(252,),
                interaction_method="product",
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": -1.0},
            momentum={"mom_252": 2.0},
        )
        assert result["pe_x_mom_252"] == pytest.approx(-2.0)

    def test_all_ratios_all_windows(self):
        calc = FundamentalMomentumCalculator()
        fundamentals = {"pe": 1.0, "pb": 0.5, "roe": -0.3, "dividend_yield": 0.8}
        momentum = {"mom_21": 0.2, "mom_63": 0.4, "mom_126": 0.6, "mom_252": 0.8}
        result = calc.compute_interactions(fundamentals, momentum)
        # 4 ratios * 4 windows = 16 interactions
        assert len(result) == 16
        assert "pe_x_mom_21" in result
        assert "dividend_yield_x_mom_252" in result


# ---------------------------------------------------------------------------
# TestComputeInteractions — Ratio
# ---------------------------------------------------------------------------
class TestComputeInteractionsRatio:
    def test_basic_ratio(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pb",),
                momentum_windows=(63,),
                interaction_method="ratio",
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pb": 2.0},
            momentum={"mom_63": 1.0},
        )
        # 2.0 / (1.0 + 1e-8) ≈ 2.0
        assert result["pb_x_mom_63"] == pytest.approx(2.0, abs=1e-6)

    def test_near_zero_denominator(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21,),
                interaction_method="ratio",
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": 1.0},
            momentum={"mom_21": 0.0},
        )
        # 1.0 / (0.0 + 1e-8) = 1e8 — large but finite
        assert np.isfinite(result["pe_x_mom_21"])
        assert result["pe_x_mom_21"] > 1e6


# ---------------------------------------------------------------------------
# TestComputeInteractions — Residual
# ---------------------------------------------------------------------------
class TestComputeInteractionsResidual:
    def test_basic_residual(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("roe",),
                momentum_windows=(126,),
                interaction_method="residual",
            )
        )
        result = calc.compute_interactions(
            fundamentals={"roe": 0.5},
            momentum={"mom_126": 1.5},
        )
        # residual = m - f = 1.5 - 0.5 = 1.0
        assert result["roe_x_mom_126"] == pytest.approx(1.0)

    def test_residual_symmetry(self):
        """Residual(f=a, m=b) = -Residual(f=b, m=a)."""
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21,),
                interaction_method="residual",
            )
        )
        r1 = calc.compute_interactions(
            fundamentals={"pe": 2.0},
            momentum={"mom_21": 3.0},
        )
        r2 = calc.compute_interactions(
            fundamentals={"pe": 3.0},
            momentum={"mom_21": 2.0},
        )
        assert r1["pe_x_mom_21"] == pytest.approx(-r2["pe_x_mom_21"])


# ---------------------------------------------------------------------------
# TestComputeInteractions — Edge Cases
# ---------------------------------------------------------------------------
class TestComputeInteractionsEdgeCases:
    def test_nan_fundamental_skipped(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe", "pb"),
                momentum_windows=(21,),
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": float("nan"), "pb": 1.0},
            momentum={"mom_21": 0.5},
        )
        assert "pe_x_mom_21" not in result
        assert "pb_x_mom_21" in result

    def test_nan_momentum_skipped(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21, 63),
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": 1.0},
            momentum={"mom_21": float("nan"), "mom_63": 0.5},
        )
        assert "pe_x_mom_21" not in result
        assert "pe_x_mom_63" in result

    def test_missing_fundamental_key(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe", "pb"),
                momentum_windows=(21,),
            )
        )
        # Only supply "pe", omit "pb"
        result = calc.compute_interactions(
            fundamentals={"pe": 1.0},
            momentum={"mom_21": 0.5},
        )
        assert "pe_x_mom_21" in result
        assert "pb_x_mom_21" not in result

    def test_missing_momentum_key(self):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21, 63),
            )
        )
        result = calc.compute_interactions(
            fundamentals={"pe": 1.0},
            momentum={"mom_21": 0.5},  # mom_63 missing
        )
        assert "pe_x_mom_21" in result
        assert "pe_x_mom_63" not in result

    def test_unknown_method_raises(self):
        calc = FundamentalMomentumCalculator(FundamentalMomentumConfig(interaction_method="bogus"))
        with pytest.raises(ValueError, match="Unknown interaction method"):
            calc.compute_interactions(
                fundamentals={"pe": 1.0},
                momentum={"mom_21": 0.5},
            )


# ---------------------------------------------------------------------------
# TestValueMomentumSpread
# ---------------------------------------------------------------------------
class TestValueMomentumSpread:
    def test_cheap_with_momentum(self):
        calc = FundamentalMomentumCalculator()
        # Cheap stock (low PE → negative z-score) with positive momentum
        spread = calc.value_momentum_spread(pe_zscore=-1.5, mom_12m_zscore=1.0)
        # -(-1.5) + 1.0 = 2.5
        assert spread == pytest.approx(2.5)

    def test_expensive_with_negative_momentum(self):
        calc = FundamentalMomentumCalculator()
        spread = calc.value_momentum_spread(pe_zscore=2.0, mom_12m_zscore=-1.0)
        # -(2.0) + (-1.0) = -3.0
        assert spread == pytest.approx(-3.0)

    def test_neutral(self):
        calc = FundamentalMomentumCalculator()
        spread = calc.value_momentum_spread(pe_zscore=0.0, mom_12m_zscore=0.0)
        assert spread == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestBatchCompute
# ---------------------------------------------------------------------------
class TestBatchCompute:
    @pytest.fixture()
    def cross_section_df(self):
        """5-stock cross section with fundamentals and momentum."""
        rng = np.random.default_rng(42)
        return pd.DataFrame(
            {
                "ticker": ["AAPL", "MSFT", "GOOG", "AMZN", "META"],
                "pe": [25.0, 30.0, 22.0, 80.0, 15.0],
                "pb": [40.0, 12.0, 6.0, 15.0, 5.0],
                "roe": [1.5, 0.4, 0.3, 0.2, 0.35],
                "dividend_yield": [0.005, 0.008, 0.0, 0.0, 0.0],
                "mom_21": rng.normal(0, 0.05, 5),
                "mom_63": rng.normal(0, 0.08, 5),
                "mom_126": rng.normal(0, 0.12, 5),
                "mom_252": rng.normal(0, 0.20, 5),
            }
        )

    def test_adds_interaction_columns(self, cross_section_df):
        calc = FundamentalMomentumCalculator()
        result = calc.batch_compute(cross_section_df)
        # 4 ratios * 4 windows + vm_spread = 17 new columns
        new_cols = set(result.columns) - set(cross_section_df.columns)
        assert "pe_x_mom_21" in new_cols
        assert "vm_spread" in new_cols
        assert len(new_cols) == 17

    def test_original_unchanged(self, cross_section_df):
        calc = FundamentalMomentumCalculator()
        original_cols = list(cross_section_df.columns)
        calc.batch_compute(cross_section_df)
        assert list(cross_section_df.columns) == original_cols

    def test_vm_spread_values(self, cross_section_df):
        calc = FundamentalMomentumCalculator()
        result = calc.batch_compute(cross_section_df)
        # vm_spread = -z(PE) + z(mom_252)
        pe_z = calc.z_score_normalize(cross_section_df["pe"].values)
        mom252_z = calc.z_score_normalize(cross_section_df["mom_252"].values)
        expected = -pe_z + mom252_z
        np.testing.assert_array_almost_equal(result["vm_spread"].values, expected)

    def test_missing_column_fills_nan(self):
        """DataFrame missing a momentum column → NaN interactions."""
        df = pd.DataFrame(
            {
                "pe": [10.0, 20.0, 30.0],
                "mom_21": [0.01, 0.02, 0.03],
                # mom_63, mom_126, mom_252 missing
            }
        )
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(
                fundamental_ratios=("pe",),
                momentum_windows=(21, 63),
            )
        )
        result = calc.batch_compute(df)
        # pe_x_mom_21 should be computed
        assert not result["pe_x_mom_21"].isna().all()
        # pe_x_mom_63 should be all NaN (column missing)
        assert result["pe_x_mom_63"].isna().all()

    def test_batch_product_method(self, cross_section_df):
        calc = FundamentalMomentumCalculator(
            FundamentalMomentumConfig(interaction_method="product")
        )
        result = calc.batch_compute(cross_section_df)
        # Spot-check: product of two z-scored arrays
        pe_z = calc.z_score_normalize(cross_section_df["pe"].values)
        mom21_z = calc.z_score_normalize(cross_section_df["mom_21"].values)
        expected = pe_z * mom21_z
        np.testing.assert_array_almost_equal(
            result["pe_x_mom_21"].values,
            expected,
        )
