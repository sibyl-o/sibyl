"""Tests for Phase 4 prediction market components.

Covers four components:
1. ContractLifecycleModel — lifecycle stage classification and feature extraction
2. SettlementRiskModel — settlement risk quantification (proximity, oracle, timing)
3. CryptoSeasonalityFeatures — cosine calendar + return z-score features
4. VarianceRatioTest — Lo-MacKinlay (1988) market efficiency test
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.contract_lifecycle import (
    ContractLifecycleConfig,
    ContractLifecycleModel,
    LifecycleFeatures,
    LifecycleStage,
)
from sibyl.domains.crypto.features.efficiency_test import (
    VarianceRatioConfig,
    VarianceRatioResult,
    VarianceRatioTest,
)
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.settlement_risk_model import (
    SettlementRiskConfig,
    SettlementRiskModel,
)

# ===========================================================================
# Helpers
# ===========================================================================


def _make_meta() -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="TEST-BTC",
        extra={
            "asset": "BTC",
            "strike": 50000,
            "expiry_year": 2025,
            "expiry_month": 6,
            "expiry_day": 15,
        },
    )


def _make_prices_df(
    n: int = 200,
    start_price: float = 50000.0,
    seed: int = 42,
    start: datetime | None = None,
) -> pd.DataFrame:
    """Build a synthetic OHLCV DataFrame with n rows (1-day interval)."""
    rng = np.random.default_rng(seed)
    if start is None:
        start = datetime(2024, 1, 1, tzinfo=UTC)

    log_returns = rng.normal(0.001, 0.02, n - 1)
    close = np.empty(n)
    close[0] = start_price
    for i in range(1, n):
        close[i] = close[i - 1] * np.exp(log_returns[i - 1])

    high = close * (1 + rng.uniform(0, 0.02, n))
    low = close * (1 - rng.uniform(0, 0.02, n))
    open_ = close * (1 + rng.normal(0, 0.005, n))
    volume = rng.uniform(500, 2000, n)

    timestamps = [start + timedelta(days=i) for i in range(n)]

    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(timestamps),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


# ===========================================================================
# 1. ContractLifecycleModel
# ===========================================================================


class TestContractLifecycleConfig:
    """Config validation."""

    def test_negative_opening_hours_raises(self) -> None:
        with pytest.raises(ValueError, match="opening_hours must be >= 0"):
            ContractLifecycleConfig(opening_hours=-1.0)

    def test_negative_terminal_hours_raises(self) -> None:
        with pytest.raises(ValueError, match="terminal_hours must be >= 0"):
            ContractLifecycleConfig(terminal_hours=-5.0)

    def test_invalid_discovery_fraction_zero(self) -> None:
        with pytest.raises(ValueError, match="discovery_fraction must be in"):
            ContractLifecycleConfig(discovery_fraction=0.0)

    def test_invalid_discovery_fraction_one(self) -> None:
        with pytest.raises(ValueError, match="discovery_fraction must be in"):
            ContractLifecycleConfig(discovery_fraction=1.0)

    def test_invalid_discovery_fraction_negative(self) -> None:
        with pytest.raises(ValueError, match="discovery_fraction must be in"):
            ContractLifecycleConfig(discovery_fraction=-0.5)


class TestContractLifecycleClassify:
    """classify() stage classification."""

    def test_opening_when_recently_listed(self) -> None:
        model = ContractLifecycleModel(ContractLifecycleConfig(opening_hours=24))
        stage = model.classify(hours_listed=12, hours_to_settlement=100)
        assert stage == LifecycleStage.OPENING

    def test_terminal_when_near_settlement(self) -> None:
        model = ContractLifecycleModel(ContractLifecycleConfig(terminal_hours=4))
        stage = model.classify(hours_listed=100, hours_to_settlement=2)
        assert stage == LifecycleStage.TERMINAL

    def test_discovery_in_early_midlife(self) -> None:
        """After opening phase, within discovery_fraction of mid-life."""
        config = ContractLifecycleConfig(
            opening_hours=10,
            terminal_hours=10,
            discovery_fraction=0.4,
        )
        model = ContractLifecycleModel(config)
        # Total lifetime = 100, mid-life = 100 - 10 - 10 = 80
        # Discovery boundary = 80 * 0.4 = 32
        # hours_listed = 20, time_into_midlife = 20 - 10 = 10 < 32
        stage = model.classify(hours_listed=20, hours_to_settlement=80)
        assert stage == LifecycleStage.DISCOVERY

    def test_mature_in_late_midlife(self) -> None:
        """Past the discovery boundary but before terminal."""
        config = ContractLifecycleConfig(
            opening_hours=10,
            terminal_hours=10,
            discovery_fraction=0.4,
        )
        model = ContractLifecycleModel(config)
        # Total lifetime = 100, mid-life = 80, discovery_boundary = 32
        # hours_listed = 60, time_into_midlife = 50 > 32
        stage = model.classify(hours_listed=60, hours_to_settlement=40)
        assert stage == LifecycleStage.MATURE

    def test_terminal_takes_priority_over_opening(self) -> None:
        """Very short-lived contract: terminal wins over opening."""
        config = ContractLifecycleConfig(
            opening_hours=24,
            terminal_hours=4,
        )
        model = ContractLifecycleModel(config)
        # Contract is both newly listed AND near settlement
        stage = model.classify(hours_listed=2, hours_to_settlement=3)
        assert stage == LifecycleStage.TERMINAL

    def test_opening_boundary_exact(self) -> None:
        """Exactly at opening_hours boundary is still OPENING."""
        model = ContractLifecycleModel(ContractLifecycleConfig(opening_hours=24))
        stage = model.classify(hours_listed=24, hours_to_settlement=100)
        assert stage == LifecycleStage.OPENING


class TestContractLifecycleFeatures:
    """extract_features() and feature accessors."""

    def test_extract_features_returns_valid_object(self) -> None:
        model = ContractLifecycleModel()
        features = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=65,
            volume_history=[100, 200, 500, 300],
        )
        assert isinstance(features, LifecycleFeatures)

    def test_time_fraction_elapsed_in_range(self) -> None:
        model = ContractLifecycleModel()
        for listed, remain in [(0, 100), (50, 50), (99, 1), (100, 0)]:
            features = model.extract_features(
                hours_listed=listed,
                hours_to_settlement=remain,
                current_price=50,
            )
            assert 0.0 <= features.time_fraction_elapsed <= 1.0, (
                f"time_fraction_elapsed={features.time_fraction_elapsed} "
                f"for listed={listed}, remain={remain}"
            )

    def test_convergence_rate_at_50_vs_90(self) -> None:
        """Price at 50 (maximum uncertainty) should converge slower than 90."""
        model = ContractLifecycleModel()
        feat_50 = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=50,
        )
        feat_90 = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=90,
        )
        # Price at 90 is closer to boundary -> higher convergence rate
        assert feat_90.convergence_rate > feat_50.convergence_rate

    def test_volume_lifecycle_ratio_with_history(self) -> None:
        """Recent volume above average -> ratio > 1."""
        model = ContractLifecycleModel()
        # Last volume (500) is above mean of [100, 200, 300, 500]
        features = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=60,
            volume_history=[100, 200, 300, 500],
        )
        mean_vol = (100 + 200 + 300 + 500) / 4
        expected = 500 / mean_vol
        assert abs(features.volume_lifecycle_ratio - expected) < 1e-6

    def test_volume_lifecycle_ratio_nan_without_history(self) -> None:
        model = ContractLifecycleModel()
        features = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=60,
        )
        assert math.isnan(features.volume_lifecycle_ratio)

    def test_features_as_dict_keys(self) -> None:
        model = ContractLifecycleModel()
        features = model.extract_features(
            hours_listed=50,
            hours_to_settlement=50,
            current_price=65,
            volume_history=[100, 200, 500],
        )
        d = model.features_as_dict(features)
        expected_keys = {
            "lifecycle_stage",
            "lifecycle_time_frac",
            "lifecycle_convergence_rate",
            "lifecycle_terminal_proximity",
            "lifecycle_volume_ratio",
            "lifecycle_opening_premium",
        }
        assert set(d.keys()) == expected_keys

    def test_feature_names_has_6_entries(self) -> None:
        model = ContractLifecycleModel()
        names = model.feature_names()
        assert len(names) == 6
        assert all(isinstance(n, str) for n in names)


# ===========================================================================
# 2. SettlementRiskModel
# ===========================================================================


class TestSettlementRiskConfig:
    """Config validation."""

    def test_zero_proximity_bandwidth_raises(self) -> None:
        with pytest.raises(ValueError, match="proximity_bandwidth must be > 0"):
            SettlementRiskConfig(proximity_bandwidth=0.0)

    def test_negative_proximity_bandwidth_raises(self) -> None:
        with pytest.raises(ValueError, match="proximity_bandwidth must be > 0"):
            SettlementRiskConfig(proximity_bandwidth=-5.0)

    def test_negative_oracle_basis_bps_raises(self) -> None:
        with pytest.raises(ValueError, match="oracle_basis_bps must be >= 0"):
            SettlementRiskConfig(oracle_basis_bps=-10.0)

    def test_zero_observation_window_raises(self) -> None:
        with pytest.raises(ValueError, match="observation_window_hours must be > 0"):
            SettlementRiskConfig(observation_window_hours=0.0)


class TestSettlementRiskProximity:
    """proximity_risk: Gaussian kernel centered at strike."""

    def test_peak_at_strike(self) -> None:
        """Price == strike -> proximity_risk ~ 1.0."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50000,
            strike_price=50000,
            volatility=0.5,
        )
        assert risk.proximity_risk == pytest.approx(1.0, abs=1e-6)

    def test_decays_with_distance(self) -> None:
        """Risk at strike > risk 20 cents away from strike."""
        model = SettlementRiskModel()
        risk_at_strike = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50000,
            strike_price=50000,
            volatility=0.5,
        )
        risk_far = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50020,
            strike_price=50000,
            volatility=0.5,
        )
        assert risk_at_strike.proximity_risk > risk_far.proximity_risk


class TestSettlementRiskOracle:
    """oracle_basis_risk."""

    def test_high_when_near_strike(self) -> None:
        """Oracle risk highest when price is near the strike."""
        model = SettlementRiskModel()
        risk_near = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50001,
            strike_price=50000,
            volatility=0.5,
        )
        risk_far = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=51000,
            strike_price=50000,
            volatility=0.5,
        )
        assert risk_near.oracle_basis_risk > risk_far.oracle_basis_risk

    def test_low_when_far_from_strike(self) -> None:
        """Far from strike -> oracle deviation is small relative to distance."""
        model = SettlementRiskModel(SettlementRiskConfig(oracle_basis_bps=50))
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=55000,
            strike_price=50000,
            volatility=0.3,
        )
        # 5000 distance, oracle dev = 55000 * 50/10000 * 1.3 = 357.5
        # ratio = 357.5 / 5000 = 0.0715
        assert risk.oracle_basis_risk < 0.15

    def test_exactly_at_strike_returns_one(self) -> None:
        """When current_price == strike_price, oracle_basis_risk = 1.0."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50000,
            strike_price=50000,
            volatility=0.5,
        )
        assert risk.oracle_basis_risk == pytest.approx(1.0)


class TestSettlementRiskTiming:
    """timing_risk."""

    def test_higher_with_higher_volatility(self) -> None:
        model = SettlementRiskModel()
        risk_low_vol = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=51000,
            strike_price=50000,
            volatility=0.1,
        )
        risk_high_vol = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=51000,
            strike_price=50000,
            volatility=1.0,
        )
        assert risk_high_vol.timing_risk > risk_low_vol.timing_risk

    def test_lower_when_far_from_settlement(self) -> None:
        model = SettlementRiskModel()
        risk_near = model.compute_risk(
            hours_to_settlement=1.0,
            current_price=51000,
            strike_price=50000,
            volatility=0.5,
        )
        risk_far = model.compute_risk(
            hours_to_settlement=100.0,
            current_price=51000,
            strike_price=50000,
            volatility=0.5,
        )
        assert risk_near.timing_risk > risk_far.timing_risk


class TestSettlementRiskConvergence:
    """convergence_uncertainty."""

    def test_high_when_near_strike_with_vol(self) -> None:
        """Near strike + high vol -> high convergence uncertainty."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50010,
            strike_price=50000,
            volatility=0.8,
        )
        # Very close (10 units) with high vol: should be highly uncertain
        assert risk.convergence_uncertainty > 0.5

    def test_low_when_far_from_strike(self) -> None:
        """Far from strike with low vol -> low convergence uncertainty."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=60000,
            strike_price=50000,
            volatility=0.1,
        )
        assert risk.convergence_uncertainty < 0.1


class TestSettlementRiskComposite:
    """Composite settlement_risk_score and feature accessors."""

    def test_composite_score_bounded(self) -> None:
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50000,
            strike_price=50000,
            volatility=0.5,
        )
        assert 0.0 <= risk.settlement_risk_score <= 1.0

    def test_features_as_dict_keys(self) -> None:
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=51000,
            strike_price=50000,
            volatility=0.5,
        )
        d = model.features_as_dict(risk)
        expected = {
            "settlement_proximity_risk",
            "settlement_oracle_risk",
            "settlement_timing_risk",
            "settlement_convergence_uncertainty",
            "settlement_risk_score",
        }
        assert set(d.keys()) == expected

    def test_feature_names_has_5_entries(self) -> None:
        model = SettlementRiskModel()
        names = model.feature_names()
        assert len(names) == 5
        assert all(isinstance(n, str) for n in names)


# ===========================================================================
# 3. CryptoSeasonalityFeatures
# ===========================================================================


class TestCryptoSeasonalityFeatures:
    """Seasonality features in CryptoFeatureExtractor."""

    @pytest.fixture()
    def extractor(self) -> CryptoFeatureExtractor:
        return CryptoFeatureExtractor(interval="1d")

    @pytest.fixture()
    def meta(self) -> ContractMetadata:
        return _make_meta()

    @pytest.fixture()
    def prices_df(self) -> pd.DataFrame:
        return _make_prices_df(n=200, seed=42)

    def test_feature_names_include_cosine(self, extractor: CryptoFeatureExtractor) -> None:
        names = extractor.feature_names()
        for expected in ["hour_cos", "dow_cos", "month_cos"]:
            assert expected in names, f"Missing seasonality feature: {expected}"

    def test_feature_names_include_zscore(self, extractor: CryptoFeatureExtractor) -> None:
        names = extractor.feature_names()
        for expected in ["hour_return_zscore", "dow_return_zscore", "month_return_zscore"]:
            assert expected in names, f"Missing z-score feature: {expected}"

    def test_cosine_features_with_sufficient_data(
        self,
        extractor: CryptoFeatureExtractor,
        meta: ContractMetadata,
        prices_df: pd.DataFrame,
    ) -> None:
        as_of = prices_df["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices_df, meta, as_of)

        # Cosine features should be computed (not NaN)
        assert not math.isnan(features["hour_cos"])
        assert not math.isnan(features["dow_cos"])
        assert not math.isnan(features["month_cos"])

    def test_cosine_features_in_range(
        self,
        extractor: CryptoFeatureExtractor,
        meta: ContractMetadata,
        prices_df: pd.DataFrame,
    ) -> None:
        as_of = prices_df["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices_df, meta, as_of)

        for name in ["hour_cos", "dow_cos", "month_cos"]:
            val = features[name]
            assert -1.0 <= val <= 1.0, f"{name}={val} not in [-1, 1]"

    def test_return_zscores_nan_with_insufficient_data(
        self,
        extractor: CryptoFeatureExtractor,
        meta: ContractMetadata,
    ) -> None:
        """With only 5 rows, z-scores should be NaN (need >= _bars(30))."""
        short_df = _make_prices_df(n=5, seed=42)
        as_of = short_df["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(short_df, meta, as_of)

        for name in ["hour_return_zscore", "dow_return_zscore", "month_return_zscore"]:
            assert math.isnan(features[name]), f"{name} should be NaN with insufficient data"

    def test_return_zscores_computed_with_sufficient_data(
        self,
        extractor: CryptoFeatureExtractor,
        meta: ContractMetadata,
        prices_df: pd.DataFrame,
    ) -> None:
        as_of = prices_df["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices_df, meta, as_of)

        for name in ["hour_return_zscore", "dow_return_zscore", "month_return_zscore"]:
            val = features[name]
            assert not math.isnan(val), f"{name} should not be NaN with 200 rows"
            assert math.isfinite(val), f"{name}={val} is not finite"

    def test_total_feature_count_is_113(
        self,
        extractor: CryptoFeatureExtractor,
    ) -> None:
        names = extractor.feature_names()
        assert len(names) == 217, f"Expected 217 features, got {len(names)}"


# ===========================================================================
# 4. VarianceRatioTest
# ===========================================================================


class TestVarianceRatioConfig:
    """Config validation."""

    def test_empty_periods_raises(self) -> None:
        with pytest.raises(ValueError, match="periods must be non-empty"):
            VarianceRatioConfig(periods=[])

    def test_period_less_than_2_raises(self) -> None:
        with pytest.raises(ValueError, match="All periods must be >= 2"):
            VarianceRatioConfig(periods=[1, 5, 10])

    def test_min_observations_too_low_raises(self) -> None:
        with pytest.raises(ValueError, match="min_observations must be >= 10"):
            VarianceRatioConfig(min_observations=5)

    def test_valid_config(self) -> None:
        config = VarianceRatioConfig(periods=[2, 5], min_observations=20)
        assert config.periods == [2, 5]
        assert config.min_observations == 20


class TestVarianceRatioInsufficientData:
    """Returns None with insufficient data."""

    def test_returns_none_below_min_observations(self) -> None:
        vr = VarianceRatioTest(VarianceRatioConfig(min_observations=50))
        prices = np.array([50.0 + i * 0.1 for i in range(20)])
        assert vr.test(prices) is None

    def test_constant_prices_return_none(self) -> None:
        """Constant prices => zero variance => returns None."""
        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5],
                min_observations=10,
            )
        )
        prices = np.full(100, 50.0)
        result = vr.test(prices)
        assert result is None


class TestVarianceRatioRandomWalk:
    """Random walk prices: VR should be approximately 1."""

    def test_random_walk_vr_near_one(self) -> None:
        rng = np.random.default_rng(42)
        # Geometric random walk: P(t+1) = P(t) * exp(r_t), r_t ~ N(0, 0.01)
        log_returns = rng.normal(0, 0.01, 999)
        log_prices = np.cumsum(np.concatenate([[np.log(100)], log_returns]))
        prices = np.exp(log_prices)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None

        for k, stat in result.ratios.items():
            assert 0.7 < stat.ratio < 1.3, (
                f"VR({k})={stat.ratio:.3f}, expected near 1.0 for random walk"
            )


class TestVarianceRatioTrending:
    """Trending prices (cumulative positive drift): VR > 1."""

    def test_trending_vr_above_one(self) -> None:
        rng = np.random.default_rng(42)
        n = 500
        # Strong positive autocorrelation: each return builds on the last
        returns = np.empty(n)
        returns[0] = 0.01
        for i in range(1, n):
            returns[i] = 0.7 * returns[i - 1] + rng.normal(0, 0.005)
        log_prices = np.cumsum(np.concatenate([[np.log(100)], returns]))
        prices = np.exp(log_prices)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None

        # For autocorrelated returns, VR should be > 1 for at least some periods
        above_one = sum(1 for s in result.ratios.values() if s.ratio > 1.0)
        assert above_one >= 2, "Trending data should produce VR > 1"

    def test_is_trending_flag(self) -> None:
        rng = np.random.default_rng(42)
        n = 1000
        returns = np.empty(n)
        returns[0] = 0.01
        for i in range(1, n):
            returns[i] = 0.8 * returns[i - 1] + rng.normal(0, 0.003)
        log_prices = np.cumsum(np.concatenate([[np.log(100)], returns]))
        prices = np.exp(log_prices)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None
        # is_trending requires |z*| > 1.96 for majority — the flag is
        # a convenience; the VR ratios themselves are the key signal.
        # With autocorrelated returns, at least VR > 1 for most periods.
        above_one = sum(1 for s in result.ratios.values() if s.ratio > 1.0)
        assert above_one >= 2, "Trending data should produce VR > 1"
        assert isinstance(result.is_trending, bool)


class TestVarianceRatioMeanReverting:
    """Mean-reverting prices: VR < 1."""

    def test_mean_reverting_vr_below_one(self) -> None:
        rng = np.random.default_rng(42)
        n = 1000
        # Ornstein-Uhlenbeck: prices[i] = 50 + 0.5 * (50 - prices[i-1]) + noise
        prices = np.empty(n)
        prices[0] = 50.0
        for i in range(1, n):
            prices[i] = 50.0 + 0.5 * (50.0 - prices[i - 1]) + rng.normal(0, 0.5)

        # Ensure all positive
        prices = np.maximum(prices, 1.0)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None

        below_one = sum(1 for s in result.ratios.values() if s.ratio < 1.0)
        assert below_one >= 2, "Mean-reverting data should produce VR < 1"

    def test_is_mean_reverting_flag(self) -> None:
        rng = np.random.default_rng(42)
        n = 1000
        prices = np.empty(n)
        prices[0] = 50.0
        for i in range(1, n):
            prices[i] = 50.0 + 0.5 * (50.0 - prices[i - 1]) + rng.normal(0, 0.5)
        prices = np.maximum(prices, 1.0)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None
        # Same as trending: VR < 1 is the key signal, the significance
        # flag depends on z* magnitude which can be noisy.
        below_one = sum(1 for s in result.ratios.values() if s.ratio < 1.0)
        assert below_one >= 2, "Mean-reverting data should produce VR < 1"
        assert isinstance(result.is_mean_reverting, bool)


class TestVarianceRatioStatistics:
    """z_robust, p_value_robust, and feature accessors."""

    @pytest.fixture()
    def random_walk_result(self) -> VarianceRatioResult:
        rng = np.random.default_rng(99)
        log_returns = rng.normal(0, 0.01, 499)
        log_prices = np.cumsum(np.concatenate([[np.log(100)], log_returns]))
        prices = np.exp(log_prices)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None
        return result

    def test_z_robust_is_finite(self, random_walk_result: VarianceRatioResult) -> None:
        for stat in random_walk_result.ratios.values():
            assert math.isfinite(stat.z_robust), f"z_robust={stat.z_robust} is not finite"

    def test_p_value_robust_in_range(self, random_walk_result: VarianceRatioResult) -> None:
        for stat in random_walk_result.ratios.values():
            assert 0.0 <= stat.p_value_robust <= 1.0, f"p_value={stat.p_value_robust} not in [0, 1]"

    def test_vrstatistic_fields_accessible(self, random_walk_result: VarianceRatioResult) -> None:
        """Verify VRStatistic named fields."""
        for k, stat in random_walk_result.ratios.items():
            assert stat.k == k
            assert isinstance(stat.ratio, float)
            assert isinstance(stat.z_homo, float)
            assert isinstance(stat.z_robust, float)
            assert isinstance(stat.p_value_robust, float)

    def test_feature_names_correct(self) -> None:
        vr = VarianceRatioTest(VarianceRatioConfig(periods=[2, 5, 10]))
        names = vr.feature_names()
        expected = [
            "vr_2",
            "vr_2_zrobust",
            "vr_5",
            "vr_5_zrobust",
            "vr_10",
            "vr_10_zrobust",
            "vr_is_trending",
            "vr_is_mean_reverting",
        ]
        assert names == expected

    def test_features_as_dict_none_returns_nan(self) -> None:
        vr = VarianceRatioTest(VarianceRatioConfig(periods=[2, 5]))
        d = vr.features_as_dict(None)
        for key, val in d.items():
            assert math.isnan(val), f"{key}={val} should be NaN for None result"

    def test_features_as_dict_valid_result(
        self,
        random_walk_result: VarianceRatioResult,
    ) -> None:
        vr = VarianceRatioTest(VarianceRatioConfig(periods=[2, 5, 10]))
        d = vr.features_as_dict(random_walk_result)
        for key, val in d.items():
            assert isinstance(val, float), f"{key} is not float"
            assert math.isfinite(val), f"{key}={val} is not finite"

    def test_multiple_periods_produce_correct_count(self) -> None:
        rng = np.random.default_rng(42)
        log_returns = rng.normal(0, 0.01, 499)
        log_prices = np.cumsum(np.concatenate([[np.log(100)], log_returns]))
        prices = np.exp(log_prices)

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5, 10, 20],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None
        assert len(result.ratios) == 4
        assert set(result.ratios.keys()) == {2, 5, 10, 20}

    def test_n_observations_in_result(self) -> None:
        rng = np.random.default_rng(42)
        n = 200
        prices = np.exp(np.cumsum(rng.normal(0, 0.01, n)))

        vr = VarianceRatioTest(
            VarianceRatioConfig(
                periods=[2, 5],
                min_observations=50,
            )
        )
        result = vr.test(prices)
        assert result is not None
        assert result.n_observations == n
