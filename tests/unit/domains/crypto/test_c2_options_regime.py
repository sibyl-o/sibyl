"""Tests for Phase 2: Options/Derivatives Alpha + Regime Detection.

Covers:
- 2A: Options fetcher + GEX features
- 2B: Options expiry features
- 2C: HMM regime detection
- 2D: IV skew features
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.data.schema import OptionsChain, OptionSummary
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

# ── Fixtures ──────────────────────────────────────────


@pytest.fixture
def extractor():
    return CryptoFeatureExtractor()


@pytest.fixture
def prices_df():
    """200-day daily price DataFrame for testing."""
    rng = np.random.default_rng(42)
    n = 200
    base_price = 50000.0
    returns = rng.normal(0.001, 0.02, n)
    prices = base_price * np.cumprod(1 + returns)

    timestamps = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": prices * (1 - rng.uniform(0, 0.01, n)),
            "high": prices * (1 + rng.uniform(0, 0.02, n)),
            "low": prices * (1 - rng.uniform(0, 0.02, n)),
            "close": prices,
            "volume": rng.uniform(1e6, 1e8, n),
        }
    )


@pytest.fixture
def meta():
    return ContractMetadata(
        domain="crypto",
        contract_type="above",
        raw_id="KXBTC-26718T090000-A55000",
        extra={
            "asset": "BTC",
            "strike": 55000,
            "expiry_year": 2027,
            "expiry_month": 6,
            "expiry_day": 15,
        },
    )


@pytest.fixture
def options_chain_df():
    """Sample options chain DataFrame."""
    return pd.DataFrame(
        {
            "timestamp": [datetime(2024, 6, 15, tzinfo=UTC)],
            "total_oi": [5_000_000_000.0],
            "max_pain_strike": [52000.0],
            "net_gamma": [150.0],
            "put_call_oi_ratio": [0.85],
            "nearest_expiry": [datetime(2024, 6, 28, 8, 0, 0, tzinfo=UTC)],
        }
    )


# ── 2A: Options Fetcher ──────────────────────────────


class TestOptionsFetcherImport:
    """Basic import and instantiation tests for OptionsFetcher."""

    def test_importable(self):
        from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher

        fetcher = OptionsFetcher()
        assert fetcher is not None

    def test_schema_types_exist(self):
        """OptionSummary and OptionsChain should be importable."""
        assert hasattr(OptionSummary, "instrument_name")
        assert hasattr(OptionSummary, "strike")
        assert hasattr(OptionSummary, "gamma")
        assert hasattr(OptionsChain, "total_oi")
        assert hasattr(OptionsChain, "max_pain_strike")
        assert hasattr(OptionsChain, "net_gamma")

    def test_option_summary_frozen(self):
        """OptionSummary should be immutable."""
        summary = OptionSummary(
            instrument_name="BTC-28JUN24-60000-C",
            strike=60000.0,
            expiry=datetime(2024, 6, 28, tzinfo=UTC),
            option_type="call",
            open_interest=1000.0,
            volume_24h=500.0,
            mark_price=0.05,
            underlying_price=55000.0,
            delta=0.4,
            gamma=0.00001,
            vega=0.15,
            theta=-0.02,
        )
        with pytest.raises(AttributeError):
            summary.strike = 70000.0  # type: ignore[misc]

    def test_options_chain_frozen(self):
        """OptionsChain should be immutable."""
        chain = OptionsChain(
            timestamp=datetime.now(UTC),
            asset="BTC",
            total_oi=5e9,
            max_pain_strike=52000.0,
            net_gamma=150.0,
            nearest_expiry=datetime(2024, 6, 28, tzinfo=UTC),
            put_call_oi_ratio=0.85,
        )
        with pytest.raises(AttributeError):
            chain.total_oi = 0.0  # type: ignore[misc]


class TestOptionsChainStore:
    """Test save/load round-trip for options chain data."""

    def test_save_load_roundtrip(self, tmp_path):
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(tmp_path)
        chains = [
            OptionsChain(
                timestamp=datetime(2024, 6, 15, tzinfo=UTC),
                asset="BTC",
                total_oi=5e9,
                max_pain_strike=52000.0,
                net_gamma=150.0,
                nearest_expiry=datetime(2024, 6, 28, tzinfo=UTC),
                put_call_oi_ratio=0.85,
            ),
            OptionsChain(
                timestamp=datetime(2024, 6, 16, tzinfo=UTC),
                asset="BTC",
                total_oi=5.1e9,
                max_pain_strike=53000.0,
                net_gamma=-50.0,
                nearest_expiry=datetime(2024, 6, 28, tzinfo=UTC),
                put_call_oi_ratio=0.90,
            ),
        ]
        store.save_options_chain("BTC", chains)
        df = store.load_options_chain("BTC")
        assert len(df) == 2
        assert "total_oi" in df.columns
        assert "max_pain_strike" in df.columns
        assert "net_gamma" in df.columns
        assert "put_call_oi_ratio" in df.columns

    def test_load_empty(self, tmp_path):
        from sibyl.domains.crypto.data.store import CryptoDataStore

        store = CryptoDataStore(tmp_path)
        df = store.load_options_chain("BTC")
        assert df.empty


# ── 2A: GEX Features ─────────────────────────────────


class TestGEXFeatures:
    """Test GEX features from options chain data."""

    def test_gex_features_with_data(self, extractor, prices_df, meta, options_chain_df):
        """GEX features should compute when options chain is provided."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of, options_chain=options_chain_df)

        # dealer_gamma_net: from net_gamma (150.0)
        assert not math.isnan(features["dealer_gamma_net"])
        assert features["dealer_gamma_net"] == 150.0

        # gamma_flip_distance: (max_pain - spot) / spot
        assert not math.isnan(features["gamma_flip_distance"])

        # max_pain_distance: (max_pain - spot) / spot
        assert not math.isnan(features["max_pain_distance"])

        # total_options_oi: log(total_oi)
        assert not math.isnan(features["total_options_oi"])
        assert features["total_options_oi"] == pytest.approx(math.log(5e9), rel=0.01)

    def test_gex_features_nan_without_data(self, extractor, prices_df, meta):
        """GEX features should be NaN when no options chain provided."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)

        for f in [
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
        ]:
            assert math.isnan(features[f]), f"{f} should be NaN without options data"

    def test_gex_in_supplementary_set(self, extractor):
        """GEX features should be supplementary (not core)."""
        core = set(extractor.core_feature_names())
        for f in [
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
        ]:
            assert f not in core, f"{f} should not be core"

    def test_gex_max_pain_positive_distance(self, extractor, prices_df, meta):
        """When max pain > spot, distance should be positive."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        spot = float(prices_df[prices_df["timestamp"] <= as_of]["close"].iloc[-1])
        # Set max pain above spot
        oc = pd.DataFrame(
            {
                "timestamp": [as_of],
                "total_oi": [1e9],
                "max_pain_strike": [spot * 1.1],  # 10% above
                "net_gamma": [100.0],
                "put_call_oi_ratio": [0.8],
                "nearest_expiry": [as_of + timedelta(days=7)],
            }
        )
        features = extractor.extract(prices_df, meta, as_of, options_chain=oc)
        assert features["max_pain_distance"] > 0

    def test_gex_max_pain_negative_distance(self, extractor, prices_df, meta):
        """When max pain < spot, distance should be negative."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        spot = float(prices_df[prices_df["timestamp"] <= as_of]["close"].iloc[-1])
        oc = pd.DataFrame(
            {
                "timestamp": [as_of],
                "total_oi": [1e9],
                "max_pain_strike": [spot * 0.9],  # 10% below
                "net_gamma": [-50.0],
                "put_call_oi_ratio": [1.2],
                "nearest_expiry": [as_of + timedelta(days=7)],
            }
        )
        features = extractor.extract(prices_df, meta, as_of, options_chain=oc)
        assert features["max_pain_distance"] < 0


# ── 2B: Options Expiry Features ──────────────────────


class TestOptionsExpiryFeatures:
    """Test options expiry features."""

    def test_expiry_features_with_chain(self, extractor, prices_df, meta, options_chain_df):
        """days_to_deribit_expiry from options chain nearest_expiry."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of, options_chain=options_chain_df)

        # nearest_expiry = June 28, as_of = June 15 → ~13 days
        assert not math.isnan(features["days_to_deribit_expiry"])
        assert 12 <= features["days_to_deribit_expiry"] <= 14

    def test_expiry_features_fallback_to_quarterly(self, extractor, prices_df, meta):
        """Without options chain, should use quarterly expiry calendar."""
        # Mid-February → next quarterly is last Friday of March
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)

        assert not math.isnan(features["days_to_deribit_expiry"])
        # Last Friday of March 2024 = March 29. Distance from Feb 15 ≈ 43 days
        assert 40 <= features["days_to_deribit_expiry"] <= 45

    def test_expiry_week_flag_near_quarterly(self, extractor, prices_df, meta):
        """expiry_week_flag should be 1.0 within 7 days of quarterly expiry."""
        # Last Friday of March 2024 = March 29
        as_of = datetime(2024, 3, 25, tzinfo=UTC)  # 4 days before
        features = extractor.extract(prices_df, meta, as_of)
        assert features["expiry_week_flag"] == 1.0

    def test_expiry_week_flag_far_from_quarterly(self, extractor, prices_df, meta):
        """expiry_week_flag should be 0.0 far from quarterly expiry."""
        as_of = datetime(2024, 2, 1, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)
        assert features["expiry_week_flag"] == 0.0

    def test_iv_term_structure_slope(self, extractor, prices_df, meta):
        """iv_term_structure_slope uses vol_7d / vol_30d ratio."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)

        # Should be computable from realized vol (no external data needed)
        if not math.isnan(features.get("vol_7d", float("nan"))) and not math.isnan(
            features.get("vol_30d", float("nan"))
        ):
            assert not math.isnan(features["iv_term_structure_slope"])

    def test_expiry_features_in_supplementary(self, extractor):
        """Options expiry features should be supplementary."""
        core = set(extractor.core_feature_names())
        for f in ["days_to_deribit_expiry", "expiry_week_flag", "iv_term_structure_slope"]:
            assert f not in core


# ── 2C: HMM Regime Detection ─────────────────────────


class TestHMMRegimeDetector:
    """Tests for HMMRegimeDetector without hmmlearn."""

    def test_importable(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        assert HMMRegimeDetector is not None

    def test_unfitted_predict_returns_nan(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        result = detector.predict(np.array([100, 101, 102, 103, 104, 105, 106, 107, 108]))
        assert math.isnan(result["hmm_regime"])
        assert math.isnan(result["hmm_bull_prob"])
        assert math.isnan(result["hmm_bear_prob"])

    def test_fitted_property(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        assert detector.fitted is False

    def test_predict_insufficient_data(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        # Even if somehow fitted, predict should handle short arrays
        result = detector.predict(np.array([100, 101]))
        assert math.isnan(result["hmm_regime"])

    def test_fit_requires_hmmlearn(self):
        """fit() should raise ImportError if hmmlearn not installed."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        prices = np.random.default_rng(42).normal(50000, 1000, 100)
        prices = np.abs(prices)  # Ensure positive

        # Will raise ImportError if hmmlearn not installed (expected in test env)
        try:
            detector.fit(prices)
            # If hmmlearn IS installed, that's fine too
            assert detector.fitted is True
        except ImportError:
            assert detector.fitted is False

    def test_fit_rejects_short_data(self):
        """fit() should reject fewer than 60 observations."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        short_prices = np.array([100.0] * 30)

        try:
            with pytest.raises(ValueError, match="at least 60"):
                detector.fit(short_prices)
        except ImportError:
            pytest.skip("hmmlearn not installed")

    def test_save_unfitted_raises(self, tmp_path):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        with pytest.raises(ValueError, match="not fitted"):
            detector.save(tmp_path / "hmm.json")

    def test_default_n_states(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        assert detector._n_states == 3

    def test_custom_params(self):
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector(n_states=4, n_iter=200, random_state=99)
        assert detector._n_states == 4
        assert detector._n_iter == 200
        assert detector._random_state == 99


class TestHMMExtractorIntegration:
    """Test HMM features flow through the extractor."""

    def test_hmm_features_none_returns_nan(self, extractor, prices_df, meta):
        """Without hmm_regime dict, features should be NaN."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)

        assert math.isnan(features["hmm_regime"])
        assert math.isnan(features["hmm_bull_prob"])
        assert math.isnan(features["hmm_bear_prob"])

    def test_hmm_features_from_dict(self, extractor, prices_df, meta):
        """Pre-computed HMM features should pass through."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        hmm_result = {
            "hmm_regime": 0.0,  # bull
            "hmm_bull_prob": 0.85,
            "hmm_bear_prob": 0.05,
        }
        features = extractor.extract(prices_df, meta, as_of, hmm_regime=hmm_result)

        assert features["hmm_regime"] == 0.0
        assert features["hmm_bull_prob"] == 0.85
        assert features["hmm_bear_prob"] == 0.05

    def test_hmm_partial_dict_fills_nan(self, extractor, prices_df, meta):
        """Incomplete HMM dict should fill missing keys with NaN."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        hmm_result = {"hmm_regime": 1.0}  # Missing bull/bear probs
        features = extractor.extract(prices_df, meta, as_of, hmm_regime=hmm_result)

        assert features["hmm_regime"] == 1.0
        assert math.isnan(features["hmm_bull_prob"])
        assert math.isnan(features["hmm_bear_prob"])

    def test_hmm_in_supplementary_set(self, extractor):
        """HMM features should be supplementary."""
        core = set(extractor.core_feature_names())
        for f in ["hmm_regime", "hmm_bull_prob", "hmm_bear_prob"]:
            assert f not in core


class TestHMMSaveLoad:
    """Test HMM save/load functionality."""

    def test_save_load_roundtrip(self, tmp_path):
        """Test save and load with mock model data."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        try:
            from hmmlearn.hmm import GaussianHMM  # noqa: F401
        except ImportError:
            pytest.skip("hmmlearn not installed")

        # Create and fit a detector
        rng = np.random.default_rng(42)
        prices = 50000 * np.cumprod(1 + rng.normal(0.001, 0.02, 100))

        detector = HMMRegimeDetector()
        detector.fit(prices)
        assert detector.fitted

        # Save and reload
        path = tmp_path / "hmm.json"
        detector.save(path)
        assert path.exists()

        loaded = HMMRegimeDetector.load(path)
        assert loaded.fitted
        assert loaded._n_states == 3

        # Predictions should be consistent
        test_prices = prices[-30:]
        orig_result = detector.predict(test_prices)
        loaded_result = loaded.predict(test_prices)

        assert orig_result["hmm_regime"] == loaded_result["hmm_regime"]

    def test_save_format_is_json(self, tmp_path):
        """Saved model should be valid JSON."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        try:
            from hmmlearn.hmm import GaussianHMM  # noqa: F401
        except ImportError:
            pytest.skip("hmmlearn not installed")

        rng = np.random.default_rng(42)
        prices = 50000 * np.cumprod(1 + rng.normal(0.001, 0.02, 100))

        detector = HMMRegimeDetector()
        detector.fit(prices)

        path = tmp_path / "hmm.json"
        detector.save(path)

        data = json.loads(path.read_text())
        assert "n_states" in data
        assert "means" in data
        assert "state_order" in data
        assert len(data["means"]) == 3


# ── 2D: IV Skew Features ─────────────────────────────


class TestIVSkewFeatures:
    """Test IV skew features."""

    def test_iv_skew_with_full_data(self, extractor, prices_df, meta):
        """IV skew features should compute when IV and cross-asset IV provided."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(
            prices_df,
            meta,
            as_of,
            implied_vol=0.65,
            cross_asset_iv=0.75,
        )

        # iv_skew_25d: (iv - vol_7d) / vol_30d
        if not math.isnan(features.get("vol_7d", float("nan"))):
            assert not math.isnan(features["iv_skew_25d"])

        # btc_eth_iv_divergence: 0.65 - 0.75 = -0.10
        assert not math.isnan(features["btc_eth_iv_divergence"])
        assert features["btc_eth_iv_divergence"] == pytest.approx(-0.10, abs=0.001)

        # iv_term_structure: iv / vol_90d
        if not math.isnan(features.get("vol_90d", float("nan"))):
            assert not math.isnan(features["iv_term_structure"])

    def test_iv_skew_nan_without_iv(self, extractor, prices_df, meta):
        """IV skew features should be NaN when IV not provided."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)

        assert math.isnan(features["iv_skew_25d"])
        assert math.isnan(features["btc_eth_iv_divergence"])
        assert math.isnan(features["iv_term_structure"])

    def test_iv_divergence_positive(self, extractor, prices_df, meta):
        """btc_eth_iv_divergence > 0 when this asset's IV exceeds cross-asset."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(
            prices_df,
            meta,
            as_of,
            implied_vol=0.80,
            cross_asset_iv=0.60,
        )
        assert features["btc_eth_iv_divergence"] > 0

    def test_iv_term_structure_fear_premium(self, extractor, prices_df, meta):
        """iv_term_structure > 1 when implied vol exceeds 90d realized vol."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(
            prices_df,
            meta,
            as_of,
            implied_vol=0.90,  # Very high IV
        )
        # vol_90d from test data is typically ~0.02-0.03 (daily), so IV/RV >> 1
        if not math.isnan(features["iv_term_structure"]):
            assert features["iv_term_structure"] > 1.0

    def test_iv_skew_in_supplementary(self, extractor):
        """IV skew features should be supplementary."""
        core = set(extractor.core_feature_names())
        for f in ["iv_skew_25d", "btc_eth_iv_divergence", "iv_term_structure"]:
            assert f not in core


# ── Feature Count & Integration ───────────────────────


class TestPhase2FeatureIntegration:
    """Verify all Phase 2 features integrate correctly."""

    def test_total_feature_count(self, extractor):
        """Should have 118 total features after all additions."""
        assert len(extractor.feature_names()) == 223

    def test_phase2_features_exist(self, extractor):
        """All 13 Phase 2 features should be in the feature list."""
        names = extractor.feature_names()
        phase2 = [
            # 2A: GEX
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            # 2B: Options expiry
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            # 2C: HMM regime
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            # 2D: IV skew
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
        ]
        for f in phase2:
            assert f in names, f"Missing feature: {f}"

    def test_all_phase2_supplementary(self, extractor):
        """All Phase 2 features should be supplementary."""
        core = set(extractor.core_feature_names())
        phase2 = {
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
        }
        assert core.isdisjoint(phase2), f"Phase 2 features in core: {core & phase2}"

    def test_core_count_unchanged(self, extractor):
        """Core features should be 76 (OHLCV + calendar + event + entropy +
        CUSUM + realized + seasonality + microstructure). MEV/DEX (5) and
        KOL (6) and Kalshi (6) are supplementary — they require optional
        ingest fetchers, so their absence shouldn't break core feature
        coverage."""
        assert len(extractor.core_feature_names()) == 76

    def test_empty_features_all_nan(self, extractor):
        """_empty_features() should return 118 NaN values."""
        empty = extractor._empty_features()
        assert len(empty) == 223
        for name, val in empty.items():
            assert math.isnan(val), f"{name} should be NaN in empty features"

    def test_extract_returns_all_features(self, extractor, prices_df, meta):
        """extract() should return all 118 features."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        features = extractor.extract(prices_df, meta, as_of)
        assert len(features) == 223

    def test_extract_with_all_inputs(self, extractor, prices_df, meta, options_chain_df):
        """Extract with every optional input provided."""
        as_of = datetime(2024, 6, 15, tzinfo=UTC)
        hmm_result = {"hmm_regime": 0.0, "hmm_bull_prob": 0.8, "hmm_bear_prob": 0.1}

        features = extractor.extract(
            prices_df,
            meta,
            as_of,
            implied_vol=0.65,
            cross_asset_iv=0.70,
            options_chain=options_chain_df,
            hmm_regime=hmm_result,
        )
        assert len(features) == 223
        # GEX should be populated
        assert not math.isnan(features["dealer_gamma_net"])
        # HMM should be populated
        assert features["hmm_regime"] == 0.0
        # IV skew should be populated
        assert not math.isnan(features["btc_eth_iv_divergence"])


# ── Quarterly Expiry Calendar ─────────────────────────


class TestQuarterlyExpiry:
    """Test the quarterly expiry calculation."""

    def test_next_quarterly_from_jan(self, extractor):
        """From January, next quarterly should be last Friday of March."""
        result = extractor._next_quarterly_expiry(datetime(2024, 1, 15, tzinfo=UTC))
        # Last Friday of March 2024 = March 29
        assert result.month == 3
        assert result.weekday() == 4  # Friday
        assert result.day >= 22  # Must be in the last week

    def test_next_quarterly_from_dec(self, extractor):
        """From late December, next quarterly should be March of next year."""
        result = extractor._next_quarterly_expiry(datetime(2024, 12, 28, tzinfo=UTC))
        # Already past Dec quarterly → should be March 2025
        assert result.year == 2025
        assert result.month == 3
        assert result.weekday() == 4

    def test_next_quarterly_always_friday(self, extractor):
        """Quarterly expiry should always be a Friday."""
        test_dates = [
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 4, 15, tzinfo=UTC),
            datetime(2024, 7, 1, tzinfo=UTC),
            datetime(2024, 10, 15, tzinfo=UTC),
        ]
        for dt in test_dates:
            result = extractor._next_quarterly_expiry(dt)
            assert result.weekday() == 4, f"Expiry from {dt} should be Friday, got {result}"

    def test_next_quarterly_always_future(self, extractor):
        """Next quarterly should always be after as_of."""
        test_dates = [
            datetime(2024, 3, 28, tzinfo=UTC),  # Day before March expiry
            datetime(2024, 6, 1, tzinfo=UTC),
            datetime(2024, 9, 20, tzinfo=UTC),
        ]
        for dt in test_dates:
            result = extractor._next_quarterly_expiry(dt)
            assert result > dt, f"Expiry {result} should be after {dt}"


# ── pyproject.toml extras ────────────────────────────


class TestCryptoMLExtras:
    """Test crypto-ml extras group was added."""

    def test_pyproject_has_crypto_ml(self):
        """pyproject.toml should have crypto-ml extras."""
        pyproject = Path(__file__).parents[4] / "pyproject.toml"
        content = pyproject.read_text()
        assert "crypto-ml" in content
        assert "hmmlearn" in content
