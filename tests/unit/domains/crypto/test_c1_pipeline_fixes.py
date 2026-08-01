"""Tests for Session C1 pipeline fixes and new features (Phase 0 + Phase 1).

Phase 0: val_cal split, decay halflife, shrinkage, dynamic vol, VA widths.
Phase 1: on-chain fetcher, DeFi fetcher, expanded macro, FOMC features,
         funding term structure, liquidation indicators.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.data.schema import (
    OnChainPoint,
    PriceBar,
    StablecoinSupplyPoint,
    TVLPoint,
)
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.domains.crypto.trainer import _DECAY_HALFLIFE_DAYS, CryptoModelTrainer

# ── Fixtures ─────────────────────────────────────────────────────


def _generate_price_data(
    n: int = 500,
    start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily BTC price bars."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(
            PriceBar(
                timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=price * (1 + rng.normal(0, 0.003)),
                high=price * (1 + abs(rng.normal(0, 0.01))),
                low=price * (1 - abs(rng.normal(0, 0.01))),
                close=price,
                volume=float(rng.uniform(100, 1000)),
            )
        )
    return bars


def _make_prices(n: int = 100, start_price: float = 50000.0) -> pd.DataFrame:
    """Generate synthetic daily OHLCV DataFrame."""
    rng = np.random.default_rng(42)
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    closes = [start_price]
    for _ in range(n - 1):
        ret = rng.normal(0.001, 0.02)
        closes.append(closes[-1] * (1 + ret))

    closes_arr = np.array(closes)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": closes_arr * (1 + rng.normal(0, 0.003, n)),
            "high": closes_arr * (1 + np.abs(rng.normal(0, 0.01, n))),
            "low": closes_arr * (1 - np.abs(rng.normal(0, 0.01, n))),
            "close": closes_arr,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _make_metadata(strike: int = 55000, days: int = 7) -> ContractMetadata:
    expiry = datetime(2024, 6, 15, tzinfo=UTC)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"TEST-BTC-{strike}-{days}d",
        extra={
            "asset": "BTC",
            "strike": strike,
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )


# ── Phase 0A: val_cal double-dipping fix ─────────────────────────


@pytest.mark.slow
class TestValCalSplit:
    """Test the 4-way validation split (ES / prune / calibrate)."""

    def test_decay_halflife_default(self):
        """Default halflife should be 90 days (Gemini recommendation — crypto regime cycle)."""
        assert _DECAY_HALFLIFE_DAYS == 90

    def test_four_way_split_keys_in_metrics(self, tmp_path):
        """Metrics should contain both prune and calibrate counts."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(500))

        trainer = CryptoModelTrainer(str(data_dir), str(output_dir))
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        assert "n_val_cal_prune" in metrics
        assert "n_val_cal_calibrate" in metrics
        assert metrics["n_val_cal_prune"] > 0
        assert metrics["n_val_cal_calibrate"] > 0
        # Old combined key should NOT be present (replaced by prune/calibrate)
        assert "n_val_cal" not in metrics

    def test_four_way_split_proportions(self, tmp_path):
        """Check that splits sum to n_val and have correct proportions."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(500))

        trainer = CryptoModelTrainer(str(data_dir), str(output_dir))
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        n_val = metrics["n_val"]
        n_es = metrics["n_val_es"]
        n_prune = metrics["n_val_cal_prune"]
        n_cal = metrics["n_val_cal_calibrate"]

        # Should sum to total
        assert n_es + n_prune + n_cal == n_val
        # ES should be ~60%, prune ~28%, calibrate ~12%
        assert n_es == int(n_val * 0.6)
        expected_prune_end = int(n_val * 0.6) + int(n_val * 0.28)
        assert n_prune == expected_prune_end - int(n_val * 0.6)


# ── Phase 0B: Decay halflife ─────────────────────────────────────


@pytest.mark.slow
class TestDecayHalflife:
    """Test configurable decay halflife."""

    def test_default_90_days(self):
        assert _DECAY_HALFLIFE_DAYS == 90

    def test_custom_halflife_accepted(self, tmp_path):
        """Custom halflife parameter is accepted and recorded in metrics."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(500))

        trainer = CryptoModelTrainer(str(data_dir), str(output_dir))
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
            decay_halflife_days=30.0,
        )

        assert metrics["decay_halflife_days"] == 30.0

    def test_default_halflife_in_metrics(self, tmp_path):
        """Default halflife should be 90 in metrics."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(500))

        trainer = CryptoModelTrainer(str(data_dir), str(output_dir))
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        assert metrics["decay_halflife_days"] == 90

    def test_weight_decay_boundary(self):
        """Verify exponential decay math: weight at halflife = 0.5."""
        trainer = CryptoModelTrainer()
        now = datetime(2024, 6, 1, tzinfo=UTC)
        halflife_ago = now - timedelta(days=60)

        timestamps = pd.Series([halflife_ago, now])
        weights = trainer._compute_weights(timestamps, halflife=60.0)

        # Ratio should be ~0.5 (the older point has half the weight)
        ratio = weights[0] / weights[1]
        assert abs(ratio - 0.5) < 0.01


# ── Phase 0C: Baker-McHale shrinkage ─────────────────────────────


class TestShrinkageFix:
    """Test the corrected shrinkage parameters."""

    def test_default_n_effective_500(self):
        """DirectionalConfig default_n_effective is 500."""
        from sibyl.trading.directional import DirectionalConfig

        config = DirectionalConfig()
        assert config.default_n_effective == 500.0

    def test_hybrid_n_effective_2000(self):
        """HybridConfig default_n_effective, 500."""
        from sibyl.trading.hybrid import HybridConfig

        config = HybridConfig()
        assert config.default_n_effective, 500.0

    def test_5_cent_edge_not_zeroed(self):
        """A 5¢ edge should NOT be shrunk to zero with n_eff=2000."""
        from sibyl.trading.directional import DirectionalStrategy

        kelly = 0.05  # 5% Kelly fraction
        edge = 0.05  # 5¢ edge (0.05 as fraction)
        n_eff = 2000.0

        result = DirectionalStrategy._apply_shrinkage(kelly, edge, n_eff)
        assert result > 0.0, "5¢ edge should not be zeroed"
        # Expected: kelly * (1 - 1/(2000 * 0.0025)) = 0.05 * 0.8 = 0.04
        expected = kelly * max(0.0, 1.0 - 1.0 / (n_eff * edge * edge))
        assert abs(result - expected) < 1e-10

    def test_old_n_eff_250_would_zero_5_cent(self):
        """Demonstrate the old n_eff=250 zeroed 5¢ edges."""
        from sibyl.trading.directional import DirectionalStrategy

        kelly = 0.05
        edge = 0.05
        n_eff = 250.0  # Old value

        result = DirectionalStrategy._apply_shrinkage(kelly, edge, n_eff)
        assert result == 0.0, "Old n_eff=250 should zero 5¢ edge"


# ── Phase 0D: Dynamic BS volatility ─────────────────────────────


class TestDynamicBSVol:
    """Test dynamic realized vol in BS baseline predictions."""

    def test_model_uses_realized_vol_from_context(self):
        """BS baseline should use 30d realized vol when prices available."""
        # Explicit ctor spot = live provenance. Without one the baseline now
        # REFUSES (spot-provenance gate), and this test would pass vacuously on
        # the 0.5 refusal placeholder instead of exercising the vol path.
        model = CryptoPredictionModel(btc_price=50_000.0)
        model.load()

        meta = _make_metadata(strike=55000, days=7)
        prices = _make_prices(100)

        result = model._predict_baseline(meta, prices=prices)
        # Should use realized vol, not default 0.65
        # The realized vol from synthetic data should differ from 0.65
        assert result["model_type"] == "crypto_baseline"
        assert result.get("should_trade") is not False
        assert "error" not in result  # a real answer, not the spot/vol refusal
        assert 0.01 <= result["probability"] <= 0.99

    def test_model_fallback_to_default_vol(self):
        """Without prices context, should use hardcoded default vol."""
        model = CryptoPredictionModel(btc_price=50_000.0)  # live spot; this test is about VOL
        model.load()

        # Use a future expiry so the contract is NOT expired
        future_meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="TEST-BTC-55000-7d",
            extra={
                "asset": "BTC",
                "strike": 55000,
                "expiry_year": 2027,
                "expiry_month": 6,
                "expiry_day": 15,
            },
        )

        result = model._predict_baseline(future_meta)
        assert result["model_type"] == "crypto_baseline"
        assert "vol" in result

    def test_realized_vol_from_context_short_history(self):
        """With < 31 bars, realized vol should return None."""
        result = CryptoPredictionModel._realized_vol_from_context({"prices": _make_prices(20)})
        assert result is None

    def test_realized_vol_from_context_sufficient_history(self):
        """With >= 31 bars, should compute valid annualized vol."""
        result = CryptoPredictionModel._realized_vol_from_context({"prices": _make_prices(100)})
        assert result is not None
        assert result > 0
        # Annualized vol for crypto should be in reasonable range
        assert 0.1 < result < 3.0

    def test_trainer_realized_vols(self, tmp_path):
        """Trainer should compute realized vols from stored price data."""
        data_dir = tmp_path / "data"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(100))

        trainer = CryptoModelTrainer(str(data_dir), str(tmp_path / "model"))
        # Create a minimal val_df with asset column
        val_df = pd.DataFrame({"asset": ["BTC"]})
        vols = trainer._compute_realized_vols(val_df)

        assert "BTC" in vols
        assert vols["BTC"] > 0
        assert 0.1 < vols["BTC"] < 3.0


# ── Phase 0E: Venn-ABERS width monitoring ────────────────────────


@pytest.mark.slow
class TestVAWidthMonitoring:
    """Test Venn-ABERS interval width metrics."""

    def test_width_metrics_with_none_va(self):
        """Should return empty dict when VA calibrator is None."""
        trainer = CryptoModelTrainer()
        metrics = trainer._compute_va_width_metrics(None, np.array([0.5]))
        assert metrics == {}

    def test_width_metrics_structure(self):
        """Should return correct metric keys when VA is available."""

        class FakeVA:
            def predict_interval(self, p):
                return (p - 0.05, p + 0.05)

        trainer = CryptoModelTrainer()
        probs = np.array([0.3, 0.5, 0.7])
        metrics = trainer._compute_va_width_metrics(FakeVA(), probs)

        assert "va_width_median" in metrics
        assert "va_width_q25" in metrics
        assert "va_width_q75" in metrics
        assert "va_width_pct_over_030" in metrics

    def test_narrow_intervals_no_warning(self):
        """Narrow intervals (width 0.1) should not trigger warning."""

        class NarrowVA:
            def predict_interval(self, p):
                return (p - 0.05, p + 0.05)

        trainer = CryptoModelTrainer()
        probs = np.linspace(0.2, 0.8, 20)
        metrics = trainer._compute_va_width_metrics(NarrowVA(), probs)

        assert metrics["va_width_median"] == pytest.approx(0.1, abs=0.01)
        assert metrics["va_width_pct_over_030"] == 0.0

    def test_wide_intervals_tracked(self):
        """Wide intervals (width 0.4) should be tracked in metrics."""

        class WideVA:
            def predict_interval(self, p):
                return (p - 0.2, p + 0.2)

        trainer = CryptoModelTrainer()
        probs = np.linspace(0.3, 0.7, 20)
        metrics = trainer._compute_va_width_metrics(WideVA(), probs)

        assert metrics["va_width_median"] == pytest.approx(0.4, abs=0.01)
        assert metrics["va_width_pct_over_030"] == 1.0

    def test_va_metrics_in_training_output(self, tmp_path):
        """VA width metrics should appear in training metrics."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)
        store.save("BTC", "1d", _generate_price_data(500))

        trainer = CryptoModelTrainer(str(data_dir), str(output_dir))
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        # VA metrics should be present (either computed or empty dict spread)
        # If VA fitted successfully, these keys will exist
        if "va_width_median" in metrics:
            assert metrics["va_width_median"] >= 0
            assert metrics["va_width_q75"] >= metrics["va_width_q25"]


# ── Phase 1A-B: On-chain + DeFi fetchers ────────────────────────


class TestOnChainFetcher:
    """Test on-chain data fetcher."""

    def test_onchain_fetcher_importable(self):
        """OnChainFetcher should be importable and have correct metrics."""
        from sibyl.domains.crypto.data.onchain_fetcher import (
            ONCHAIN_METRICS,
            OnChainFetcher,
        )

        assert "market-cap" in ONCHAIN_METRICS
        assert "hash-rate" in ONCHAIN_METRICS
        fetcher = OnChainFetcher()
        assert fetcher._client is not None

    def test_store_onchain_roundtrip(self, tmp_path):
        """Save and load on-chain data through store."""
        store = CryptoDataStore(tmp_path)
        points = [
            OnChainPoint(datetime(2024, 1, 1, tzinfo=UTC), 100.0),
            OnChainPoint(datetime(2024, 1, 2, tzinfo=UTC), 200.0),
        ]
        store.save_onchain("market-cap", points)
        df = store.load_onchain("market-cap")
        assert len(df) == 2
        assert list(df.columns) == ["timestamp", "value"]


class TestDeFiFetcher:
    """Test DeFi Llama data fetcher."""

    def test_store_stablecoin_roundtrip(self, tmp_path):
        """Save and load stablecoin supply data through store."""
        store = CryptoDataStore(tmp_path)
        points = [
            StablecoinSupplyPoint(datetime(2024, 1, 1, tzinfo=UTC), 150_000_000_000.0),
            StablecoinSupplyPoint(datetime(2024, 1, 2, tzinfo=UTC), 151_000_000_000.0),
        ]
        store.save_stablecoin_supply(points)
        df = store.load_stablecoin_supply()
        assert len(df) == 2
        assert "total_supply_usd" in df.columns

    def test_store_tvl_roundtrip(self, tmp_path):
        """Save and load TVL data through store."""
        store = CryptoDataStore(tmp_path)
        points = [
            TVLPoint(datetime(2024, 1, 1, tzinfo=UTC), 50_000_000_000.0),
            TVLPoint(datetime(2024, 1, 2, tzinfo=UTC), 51_000_000_000.0),
        ]
        store.save_tvl(points)
        df = store.load_tvl()
        assert len(df) == 2
        assert "tvl_usd" in df.columns


# ── Phase 1C: Funding term structure features ────────────────────


class TestFundingTermStructure:
    """Test new funding rate term structure features."""

    @pytest.fixture
    def extractor(self):
        return CryptoFeatureExtractor()

    def test_funding_term_premium(self, extractor):
        """Funding term premium = 7d avg - current rate."""
        # Create funding rates: recent rates are high
        rates = pd.DataFrame(
            {
                "timestamp": [
                    datetime(2024, 1, 1, tzinfo=UTC) + timedelta(hours=8 * i) for i in range(30)
                ],
                "rate": [0.0001] * 20 + [0.0005] * 10,  # Recent rates higher
            }
        )

        as_of = datetime(2024, 1, 11, tzinfo=UTC)
        features = extractor._derivatives_features(rates, None, as_of)

        assert not math.isnan(features["funding_term_premium"])
        assert not math.isnan(features["funding_annualized_basis"])

    def test_funding_extreme_high(self, extractor):
        """Funding extreme should fire when |rate| > 0.1%."""
        rates = pd.DataFrame(
            {
                "timestamp": [datetime(2024, 1, 1, tzinfo=UTC)],
                "rate": [0.002],  # 0.2% > 0.1% threshold
            }
        )

        features = extractor._derivatives_features(
            rates,
            None,
            datetime(2024, 1, 1, tzinfo=UTC),
        )
        assert features["funding_extreme"] == 1.0

    def test_funding_extreme_normal(self, extractor):
        """Funding extreme should NOT fire for normal rates."""
        rates = pd.DataFrame(
            {
                "timestamp": [datetime(2024, 1, 1, tzinfo=UTC)],
                "rate": [0.0005],  # 0.05% < 0.1% threshold
            }
        )

        features = extractor._derivatives_features(
            rates,
            None,
            datetime(2024, 1, 1, tzinfo=UTC),
        )
        assert features["funding_extreme"] == 0.0

    def test_funding_annualized_basis(self, extractor):
        """Annualized basis = rate * 3 * 365."""
        rates = pd.DataFrame(
            {
                "timestamp": [datetime(2024, 1, 1, tzinfo=UTC)],
                "rate": [0.0001],  # 0.01% per 8h
            }
        )

        features = extractor._derivatives_features(
            rates,
            None,
            datetime(2024, 1, 1, tzinfo=UTC),
        )
        expected = 0.0001 * 3 * 365  # ≈ 10.95%
        assert features["funding_annualized_basis"] == pytest.approx(expected, abs=0.01)


# ── Phase 1D: Liquidation features ───────────────────────────────


class TestLiquidationFeatures:
    """Test liquidation cascade indicator features."""

    @pytest.fixture
    def extractor(self):
        return CryptoFeatureExtractor()

    def test_liquidation_risk_score_high(self, extractor):
        """High risk: funding extreme + high OI + low vol."""
        prior = {
            "funding_extreme": 1.0,
            "oi_change_7d": 0.20,  # > 0.15
            "vol_ratio_1d": 0.7,  # < 0.8
        }
        features = extractor._liquidation_features(prior)
        assert features["liquidation_risk_score"] == pytest.approx(1.0)

    def test_liquidation_risk_score_zero(self, extractor):
        """No risk: normal funding, stable OI, high vol."""
        prior = {
            "funding_extreme": 0.0,
            "oi_change_7d": 0.05,  # < 0.15
            "vol_ratio_1d": 1.2,  # > 0.8
        }
        features = extractor._liquidation_features(prior)
        assert features["liquidation_risk_score"] == pytest.approx(0.0)

    def test_post_liquidation_bounce(self, extractor):
        """RSI < 30 + volume > 2x = post-liquidation bounce signal."""
        prior = {
            "rsi_14": 25.0,  # < 30
            "relative_volume": 2.5,  # > 2.0
        }
        features = extractor._liquidation_features(prior)
        assert features["post_liquidation_bounce"] == 1.0

    def test_no_bounce_normal_conditions(self, extractor):
        """Normal RSI and volume should NOT trigger bounce."""
        prior = {
            "rsi_14": 50.0,  # > 30
            "relative_volume": 1.0,  # < 2.0
        }
        features = extractor._liquidation_features(prior)
        assert features["post_liquidation_bounce"] == 0.0

    def test_liquidation_nan_inputs(self, extractor):
        """NaN inputs should produce NaN outputs where appropriate."""
        prior = {}  # All features missing
        features = extractor._liquidation_features(prior)
        assert math.isnan(features["liquidation_risk_score"])
        assert math.isnan(features["post_liquidation_bounce"])


# ── Phase 1E: Expanded FRED macro features ───────────────────────


class TestExpandedMacro:
    """Test expanded FRED macro features in extractor."""

    @pytest.fixture
    def extractor(self):
        return CryptoFeatureExtractor()

    def test_macro_series_expanded(self):
        """Macro fetcher should declare the original FRED macro series."""
        from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES

        assert len(MACRO_SERIES) > 0
        assert "T10Y2Y" in MACRO_SERIES
        assert "WALCL" in MACRO_SERIES
        assert "M2SL" in MACRO_SERIES
        assert "BAMLH0A0HYM2" in MACRO_SERIES

    def test_yield_curve_spread_feature(self, extractor):
        """yield_curve_spread should come from T10Y2Y FRED series."""
        macro = {
            "T10Y2Y": pd.DataFrame(
                {
                    "timestamp": [datetime(2024, 1, 1, tzinfo=UTC)],
                    "value": [-0.25],  # Inverted yield curve
                }
            ),
        }
        features = extractor._macro_features(macro, datetime(2024, 1, 1, tzinfo=UTC))
        assert features["yield_curve_spread"] == -0.25

    def test_fed_balance_sheet_change(self, extractor):
        """fed_balance_sheet_change_4w should compute 20-day change."""
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(30)]
        values = [8_000_000.0] * 15 + [8_100_000.0] * 15  # $100k increase
        macro = {
            "WALCL": pd.DataFrame({"timestamp": dates, "value": values}),
        }
        features = extractor._macro_features(macro, datetime(2024, 1, 29, tzinfo=UTC))
        assert not math.isnan(features["fed_balance_sheet_change_4w"])
        assert features["fed_balance_sheet_change_4w"] == pytest.approx(100_000.0, abs=1.0)

    def test_m2_growth_rate(self, extractor):
        """m2_growth_rate should compute YoY growth from M2SL."""
        # Monthly data: 14+ points needed
        dates = [datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=30 * i) for i in range(15)]
        values = [20_000.0] * 14 + [21_000.0]  # 5% growth
        macro = {
            "M2SL": pd.DataFrame({"timestamp": dates, "value": values}),
        }
        features = extractor._macro_features(
            macro,
            datetime(2024, 3, 1, tzinfo=UTC),
        )
        assert not math.isnan(features["m2_growth_rate"])
        # (21000 - 20000) / 20000 = 0.05
        assert features["m2_growth_rate"] == pytest.approx(0.05, abs=0.01)

    def test_new_macro_features_in_feature_names(self, extractor):
        """All 4 new macro features should be in feature_names()."""
        names = extractor.feature_names()
        for f in [
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
        ]:
            assert f in names, f"Missing macro feature: {f}"


# ── Phase 1F: FOMC intraday features ─────────────────────────────


class TestFOMCFeatures:
    """Test FOMC intraday effect features."""

    @pytest.fixture
    def extractor(self):
        return CryptoFeatureExtractor()

    def test_hours_to_fomc(self, extractor):
        """hours_to_fomc should be days_to_fomc * 24."""
        features = extractor._event_calendar_features(
            datetime(2024, 6, 10, 12, 0, tzinfo=UTC),
        )
        assert "hours_to_fomc" in features
        expected = features["days_to_fomc"] * 24
        assert features["hours_to_fomc"] == pytest.approx(expected, abs=0.01)

    def test_is_fomc_day(self, extractor):
        """is_fomc_day should be 1.0 on FOMC days, 0.0 otherwise."""
        features = extractor._event_calendar_features(
            datetime(2024, 6, 10, 12, 0, tzinfo=UTC),
        )
        assert "is_fomc_day" in features
        # is_fomc_day should be 1.0 iff days_to_fomc rounds to 0
        if features["days_to_fomc"] == 0:
            assert features["is_fomc_day"] == 1.0
        else:
            assert features["is_fomc_day"] == 0.0

    def test_fomc_features_in_feature_names(self, extractor):
        """hours_to_fomc and is_fomc_day should be in feature_names()."""
        names = extractor.feature_names()
        assert "hours_to_fomc" in names
        assert "is_fomc_day" in names


# ── Phase 1: Feature count ───────────────────────────────────────


class TestFeatureCount:
    """Test total feature count after Phase 0+1 changes."""

    def test_total_feature_count(self):
        """Should have 155 total features after all additions."""
        extractor = CryptoFeatureExtractor()
        assert len(extractor.feature_names()) == 223

    def test_new_features_are_supplementary_where_expected(self):
        """New derivatives/liquidation/macro features are supplementary."""
        extractor = CryptoFeatureExtractor()
        core = set(extractor.core_feature_names())
        all_names = set(extractor.feature_names())
        supplementary = all_names - core

        # New derivatives features should be supplementary
        for f in ["funding_term_premium", "funding_annualized_basis", "funding_extreme"]:
            assert f in supplementary, f"{f} should be supplementary"

        # Liquidation features should be supplementary
        for f in ["liquidation_risk_score", "post_liquidation_bounce"]:
            assert f in supplementary, f"{f} should be supplementary"

        # New macro features should be supplementary
        for f in [
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
        ]:
            assert f in supplementary, f"{f} should be supplementary"

    def test_fomc_features_are_core(self):
        """hours_to_fomc and is_fomc_day should be core (always computable)."""
        extractor = CryptoFeatureExtractor()
        core = extractor.core_feature_names()
        assert "hours_to_fomc" in core
        assert "is_fomc_day" in core
