"""Tests for crypto prediction model (ML + BS baseline)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.model import CryptoPredictionModel


@pytest.fixture
def model() -> CryptoPredictionModel:
    m = CryptoPredictionModel(
        btc_price=100_000.0,
        eth_price=3_000.0,
        btc_vol=0.65,
        eth_vol=0.75,
    )
    m.load()
    return m


def _btc_metadata(strike: int, direction: str = "above", days_out: int = 7) -> ContractMetadata:
    """Create BTC contract metadata."""
    contract_type = "price_above" if direction == "above" else "price_below"
    return ContractMetadata(
        domain="crypto",
        contract_type=contract_type,
        raw_id=f"KXBTC-260301-{'T' if direction == 'above' else 'B'}{strike}",
        extra={
            "asset": "BTC",
            "strike": strike,
            "expiry_year": 2027,  # Far future to ensure positive TTE
            "expiry_month": 1,
            "expiry_day": 1,
            "direction": direction,
        },
    )


class TestPredictFull:
    def test_returns_probability(self, model):
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        assert "probability" in result
        assert 0.0 < result["probability"] < 1.0

    def test_returns_confidence(self, model):
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        assert "confidence" in result
        assert 0.0 < result["confidence"] <= 1.0

    def test_returns_model_type(self, model):
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        assert result["model_type"] == "crypto_baseline"

    def test_atm_near_half(self, model):
        """At-the-money strike should be near 50% probability."""
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        # ATM should be roughly 50% (risk-free rate shifts it slightly)
        assert 0.30 < result["probability"] < 0.70

    def test_deep_itm_high_prob(self, model):
        """Deep in-the-money (strike far below spot) -> high probability."""
        meta = _btc_metadata(50_000)  # Strike 50K, spot 100K
        result = model.predict_full("KXBTC-test", meta)
        assert result["probability"] > 0.80

    def test_deep_otm_low_prob(self, model):
        """Deep out-of-the-money (strike far above spot) -> low probability."""
        meta = _btc_metadata(200_000)  # Strike 200K, spot 100K
        result = model.predict_full("KXBTC-test", meta)
        assert result["probability"] < 0.20

    def test_below_contract_inverts(self, model):
        """price_below is complement of price_above (single-threshold tails only)."""
        meta_above = _btc_metadata(100_000, direction="above")
        meta_below = _btc_metadata(100_000, direction="below")
        prob_above = model.predict_full("KXBTC-test", meta_above)["probability"]
        prob_below = model.predict_full("KXBTC-test", meta_below)["probability"]
        assert prob_above + prob_below == pytest.approx(1.0, abs=0.02)


def _btc_between(floor: int, cap: int) -> ContractMetadata:
    """Between-bracket BTC metadata (the scalar-bracket case).

    Expiry is computed RELATIVE to now (one year out) rather than
    hardcoded: the band probability depends on time-to-expiry, so a
    fixed calendar date made every absolute-probability assertion
    downstream a date bomb — ``test_between_sane_vol_sensible_band``'s
    ``p < 0.10`` bound rotted red on 2026-07-28 as the hardcoded
    2027-01-01 expiry drew near enough to push the band probability
    over the line. A constant 365-day horizon keeps T (and therefore
    the asserted probabilities) stable forever.
    """
    expiry = datetime.now(UTC) + timedelta(days=365)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_between",
        raw_id=f"KXBTC-260301-B{(floor + cap) // 2}",
        extra={
            "asset": "BTC",
            "strike": (floor + cap) // 2,
            "strike_type": "between",
            "floor": float(floor),
            "cap": float(cap),
            "direction": "between",
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )


class TestBracketBetween:
    """between brackets get a coherent BS band probability, not P(S>K)."""

    def test_routes_to_band_path(self, model):
        result = model.predict_full("KXBTC-b", _btc_between(99_000, 101_000))
        assert result["model_type"] == "crypto_band_bs"
        assert result["band_prob_method"] == "bs_digital_spread"
        assert 0.0 < result["probability"] < 1.0

    def test_band_is_below_above_floor(self, model):
        # P(floor<=S<=cap) must be < P(S>=floor) — the band is a subset.
        band = model.predict_full("KXBTC-b", _btc_between(95_000, 105_000))["probability"]
        above_floor = model.predict_full("KXBTC-a", _btc_metadata(95_000, "above"))["probability"]
        assert band < above_floor

    def test_wider_band_higher_prob(self, model):
        narrow = model.predict_full("KXBTC-n", _btc_between(99_000, 101_000))["probability"]
        wide = model.predict_full("KXBTC-w", _btc_between(80_000, 120_000))["probability"]
        assert wide > narrow

    def test_band_matches_digital_spread(self, model):
        # Explicitly equals N(d2_floor) - N(d2_cap) under the model's vol/tte.
        from sibyl.domains.crypto.event_ladder import (
            band_probability_single,
            lognormal_p_above,
        )

        meta = _btc_between(90_000, 110_000)
        tte = model._time_to_expiry(meta)
        expected = band_probability_single(
            strike_type="between",
            floor=90_000.0,
            cap=110_000.0,
            p_above=lognormal_p_above(100_000.0, 0.65, tte, rate=model._r),
        )
        got = model.predict_full("KXBTC-b", meta)["probability"]
        assert got == pytest.approx(max(0.01, min(0.99, expected)), abs=1e-6)

    def test_does_not_satisfy_complement_identity(self, model):
        # A band is NOT 1 - anything; guard against the old threshold assumption.
        band = model.predict_full("KXBTC-b", _btc_between(99_000, 101_000))["probability"]
        assert band < 0.5  # a narrow band far from certain


class TestPredict:
    def test_predict_returns_float(self, model):
        meta = _btc_metadata(100_000)
        prob = model.predict("KXBTC-test", meta)
        assert isinstance(prob, float)
        assert 0.0 < prob < 1.0


class TestETH:
    def test_eth_prediction(self, model):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXETH-test",
            extra={
                "asset": "ETH",
                "strike": 3_000,
                "expiry_year": 2027,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXETH-test", meta)
        assert 0.0 < result["probability"] < 1.0
        assert result["asset"] == "ETH"


class TestSpotPriceUpdate:
    def test_set_spot_price(self, model):
        model.set_spot_price("BTC", 120_000.0)
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        # Higher spot -> higher P(above strike)
        assert result["probability"] > 0.50
        assert result["spot"] == 120_000.0

    def test_set_volatility(self, model):
        # Higher vol = more spread in probabilities
        model.set_volatility("BTC", 1.5)  # 150% vol
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        assert result["vol"] == 1.5

    def test_set_volatility_rejects_nonpositive(self, model):
        # vol<=0 would ZeroDivisionError the BS d2 denominator / silently flatten
        # the band prob; reject like set_spot_price does for price<=0.
        import math

        for bad in (0.0, -0.5, math.nan):
            with pytest.raises(ValueError, match="vol must be > 0"):
                model.set_volatility("BTC", bad)


class TestSpotPriceFromContext:
    """Phase 1: Spot price synced from prediction context."""

    def test_baseline_uses_injected_spot(self, model):
        """Baseline prediction uses spot_price from context, not hardcoded default."""
        meta = _btc_metadata(100_000)
        # Inject a much higher spot price via context
        result = model.predict_full("KXBTC-test", meta, spot_price=120_000.0)
        # With spot=120k and strike=100k, P(above) should be > 50%
        assert result["probability"] > 0.50
        assert result["spot"] == 120_000.0

    def test_context_spot_overrides_default(self, model):
        """Context spot_price overrides the constructor default."""
        meta = _btc_metadata(100_000)
        # Default spot is 100k; inject 50k → probability drops significantly
        result = model.predict_full("KXBTC-test", meta, spot_price=50_000.0)
        assert result["probability"] < 0.30
        assert result["spot"] == 50_000.0

    def test_zero_spot_ignored(self, model):
        """spot_price=0 is ignored (falls back to default)."""
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta, spot_price=0.0)
        # Should use default 100k, ATM → ~50%
        assert 0.30 < result["probability"] < 0.70

    def test_negative_spot_ignored(self, model):
        """Negative spot_price is ignored."""
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta, spot_price=-1.0)
        assert 0.30 < result["probability"] < 0.70

    def test_spot_persists_across_calls(self, model):
        """Injected spot persists for same asset across calls."""
        meta = _btc_metadata(100_000)
        model.predict_full("KXBTC-test", meta, spot_price=120_000.0)
        # Second call without spot_price should still use 120k
        result2 = model.predict_full("KXBTC-test", meta)
        assert result2["spot"] == 120_000.0

    def test_eth_spot_independent(self, model):
        """ETH spot injection doesn't affect BTC."""
        meta_btc = _btc_metadata(100_000)
        meta_eth = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXETH-test",
            extra={
                "asset": "ETH",
                "strike": 3_000,
                "expiry_year": 2027,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        # Inject ETH spot, not BTC
        model.predict_full("KXETH-test", meta_eth, spot_price=5_000.0)
        # BTC should still use its default
        result = model.predict_full("KXBTC-test", meta_btc)
        assert result["spot"] == 100_000.0


class TestExpiredContracts:
    """Phase 3: Expired contracts return intrinsic value, not 0.5."""

    def test_expired_itm_above(self, model):
        """Expired above-strike with spot > strike → 0.99."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-expired",
            extra={
                "asset": "BTC",
                "strike": 90_000,
                "expiry_year": 2020,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXBTC-expired", meta)
        assert result["probability"] == 0.99
        assert result["confidence"] == 0.0
        assert result.get("expired") is True

    def test_expired_otm_above(self, model):
        """Expired above-strike with spot < strike → 0.01."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-expired",
            extra={
                "asset": "BTC",
                "strike": 200_000,
                "expiry_year": 2020,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXBTC-expired", meta)
        assert result["probability"] == 0.01

    def test_expired_itm_below(self, model):
        """Expired below-strike with spot < strike → 0.99."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_below",
            raw_id="KXBTC-expired",
            extra={
                "asset": "BTC",
                "strike": 200_000,
                "expiry_year": 2020,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXBTC-expired", meta)
        assert result["probability"] == 0.99

    def test_expired_otm_below(self, model):
        """Expired below-strike with spot > strike → 0.01."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_below",
            raw_id="KXBTC-expired",
            extra={
                "asset": "BTC",
                "strike": 90_000,
                "expiry_year": 2020,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXBTC-expired", meta)
        assert result["probability"] == 0.01

    def test_expired_with_injected_spot(self, model):
        """Injected spot is used for intrinsic value calculation."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-expired",
            extra={
                "asset": "BTC",
                "strike": 100_000,
                "expiry_year": 2020,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        # Inject spot above strike
        result = model.predict_full("KXBTC-expired", meta, spot_price=120_000.0)
        assert result["probability"] == 0.99

        # Inject spot below strike
        result2 = model.predict_full("KXBTC-expired", meta, spot_price=80_000.0)
        assert result2["probability"] == 0.01


class TestEdgeCases:
    def test_zero_strike(self, model):
        meta = _btc_metadata(0)
        result = model.predict_full("KXBTC-test", meta)
        assert result.get("error") == "invalid parameters"

    def test_generic_contract_type(self, model):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="generic",
            raw_id="KXBTC-UNKNOWN",
            extra={
                "asset": "BTC",
                "strike": 100_000,
                "expiry_year": 2027,
                "expiry_month": 1,
                "expiry_day": 1,
            },
        )
        result = model.predict_full("KXBTC-test", meta)
        assert result["probability"] == 0.5

    def test_load_idempotent(self, model):
        model.load()
        model.load()
        assert model._loaded

    def test_unload(self, model):
        model.unload()
        assert not model._loaded


def _make_price_df(n_bars: int = 100, base_price: float = 100_000.0) -> pd.DataFrame:
    """Create a realistic OHLCV DataFrame for testing."""
    rng = np.random.default_rng(42)
    timestamps = pd.date_range("2024-01-01", periods=n_bars, freq="1D", tz="UTC")
    closes = base_price + np.cumsum(rng.normal(0, 1000, n_bars))
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes - rng.uniform(0, 500, n_bars),
            "high": closes + rng.uniform(0, 1000, n_bars),
            "low": closes - rng.uniform(0, 1000, n_bars),
            "close": closes,
            "volume": rng.uniform(1e6, 1e8, n_bars),
        }
    )


class TestMLModel:
    """Tests for XGBoost ML prediction path."""

    def test_is_ml_false_without_model_dir(self):
        model = CryptoPredictionModel()
        model.load()
        assert not model.is_ml

    def test_is_ml_true_with_trained_model(self, tmp_path):
        """Train a real XGBoost model, save it, load into CryptoPredictionModel."""
        import xgboost as xgb

        # Train a tiny model
        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()
        assert model.is_ml
        assert model._xgb_model is not None
        assert len(model._feature_names) == 223

    def test_ml_predict_with_prices(self, tmp_path):
        """ML model produces valid predictions when price data provided."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()

        meta = _btc_metadata(100_000)
        prices = _make_price_df(100, 100_000.0)
        result = model.predict_full(
            "KXBTC-test",
            meta,
            prices=prices,
            as_of=datetime(2024, 3, 15, tzinfo=UTC),
        )

        assert result["model_type"] == "crypto_ml"
        assert 0.01 <= result["probability"] <= 0.99
        assert 0.2 <= result["confidence"] <= 0.9
        assert result["n_features"] == 223

    def test_ml_falls_back_without_prices(self, tmp_path):
        """ML model falls back to baseline when no price data provided."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()
        assert model.is_ml

        meta = _btc_metadata(100_000)
        # No prices context — should fall back to BS baseline
        result = model.predict_full("KXBTC-test", meta)
        assert result["model_type"] == "crypto_baseline"

    def test_ml_falls_back_with_insufficient_data(self, tmp_path):
        """ML model falls back when price data has too few bars for features."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()

        meta = _btc_metadata(100_000)
        # Only 1 bar — not enough for feature extraction
        prices = _make_price_df(1, 100_000.0)
        result = model.predict_full(
            "KXBTC-test",
            meta,
            prices=prices,
            as_of=datetime(2024, 1, 1, tzinfo=UTC),
        )
        # Should fall back to baseline
        assert result["model_type"] == "crypto_baseline"

    def test_unload_clears_ml_state(self, tmp_path):
        """Unload clears XGBoost model and feature names."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((50, 38))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=2, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        (tmp_path / "features.json").write_text(
            json.dumps(CryptoFeatureExtractor().feature_names())
        )

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()
        assert model.is_ml

        model.unload()
        assert not model.is_ml
        assert model._xgb_model is None
        assert model._feature_names == []

    def test_price_below_inverts_ml(self, tmp_path):
        """price_below contract inverts ML probability."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=10, max_depth=3, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()

        prices = _make_price_df(100, 100_000.0)
        as_of = datetime(2024, 3, 15, tzinfo=UTC)

        meta_above = _btc_metadata(100_000, direction="above")
        meta_below = _btc_metadata(100_000, direction="below")

        result_above = model.predict_full(
            "KXBTC-test",
            meta_above,
            prices=prices,
            as_of=as_of,
        )
        result_below = model.predict_full(
            "KXBTC-test",
            meta_below,
            prices=prices,
            as_of=as_of,
        )

        assert result_above["model_type"] == "crypto_ml"
        assert result_below["model_type"] == "crypto_ml"
        # They should sum to ~1.0 (clamping may cause slight deviation)
        total = result_above["probability"] + result_below["probability"]
        assert 0.98 <= total <= 1.02


class TestBaselineLiveVol:
    """Tests for BS baseline using live implied vol from context."""

    def test_baseline_uses_live_vol(self):
        """When implied_vol is in context, baseline uses it instead of hardcoded default."""
        model = CryptoPredictionModel(btc_price=100_000.0, btc_vol=0.65)
        model.load()

        meta = _btc_metadata(100_000, days_out=30)

        # Without live IV
        result_default = model.predict_full("KXBTC-test", meta)
        assert result_default["vol"] == 0.65

        # With live IV — should use 0.80, not 0.65
        result_live = model.predict_full("KXBTC-test", meta, implied_vol=0.80)
        assert result_live["vol"] == 0.80

        # Different vol → different probability
        assert result_default["probability"] != result_live["probability"]

    def test_baseline_falls_back_to_default_vol(self):
        """Without implied_vol in context, baseline uses hardcoded default."""
        model = CryptoPredictionModel(btc_price=100_000.0, btc_vol=0.65)
        model.load()

        meta = _btc_metadata(100_000, days_out=30)
        result = model.predict_full("KXBTC-test", meta)
        assert result["vol"] == 0.65

    def test_baseline_ignores_zero_iv(self):
        """Zero or negative implied_vol should be ignored (use default)."""
        model = CryptoPredictionModel(btc_price=100_000.0, btc_vol=0.65)
        model.load()

        meta = _btc_metadata(100_000, days_out=30)
        result = model.predict_full("KXBTC-test", meta, implied_vol=0.0)
        assert result["vol"] == 0.65


class TestVolScaleGuard:
    """S5-era root cause: Deribit historical vol is percent-scale; a raw
    percent value flowing into ``implied_vol`` (~5943% as "annualized sigma")
    blows up sigma*sqrt(tte) and clamps every scalar-bracket band to the 0.01
    floor. MAX_SANE_VOL rejects the accept test and refuses rather than
    degenerate when even the fallback comes back insane."""

    def test_baseline_percent_scale_vol_falls_back_not_degenerate(self, model):
        """A percent-scale implied_vol (59.43) fails the accept test and
        falls back to the model's sane default vol, not the insane value."""
        meta = _btc_metadata(100_000, days_out=180)
        result = model._predict_baseline(meta, implied_vol=59.43)
        assert result["vol"] == pytest.approx(0.65)  # model fixture's btc_vol default
        assert 0.0 < result["probability"] < 1.0
        assert result.get("should_trade") is not False

    def test_baseline_sane_vol_used_directly(self, model):
        meta = _btc_metadata(100_000, days_out=180)
        result = model._predict_baseline(meta, implied_vol=0.6)
        assert result["vol"] == pytest.approx(0.6)
        assert 0.0 < result["probability"] < 1.0

    def test_baseline_insane_fallback_refuses(self, model):
        """Even the realized/default fallback can't save an insane vol —
        refuse (should_trade=False) rather than feed BS a ~5943% sigma."""
        model._vols["BTC"] = 500.0  # simulated percent-scale contamination
        meta = _btc_metadata(100_000, days_out=180)
        result = model._predict_baseline(meta, implied_vol=59.43)
        assert result["should_trade"] is False
        assert result["probability"] == 0.5
        assert "insane vol" in result["error"]

    def test_between_percent_scale_vol_not_degenerate(self, model):
        """A percent-scale implied_vol falls back to the sane default vol —
        the band must NOT collapse to the 0.01 clamp floor."""
        result = model._predict_between(_btc_between(95_000, 105_000), implied_vol=59.43)
        assert result["vol"] == pytest.approx(0.65)
        assert result["should_trade"] is True
        assert result["probability"] > 0.02  # meaningfully above the 0.01 clamp

    def test_between_sane_vol_sensible_band(self, model):
        """Sane implied_vol on a near-spot bracket gives a non-degenerate band."""
        result = model._predict_between(_btc_between(95_000, 105_000), implied_vol=0.6)
        assert result["vol"] == pytest.approx(0.6)
        assert result["should_trade"] is True
        assert 0.05 < result["probability"] < 0.10

    def test_between_insane_fallback_refuses(self, model):
        model._vols["BTC"] = 500.0
        result = model._predict_between(_btc_between(99_000, 101_000), implied_vol=59.43)
        assert result["should_trade"] is False
        assert result["probability"] == 0.5


class TestPlattCalibration:
    """Tests for Platt calibration in ML model."""

    def test_platt_calibration_applied(self, tmp_path):
        """Model loads platt.json and applies calibration to ML predictions."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        feature_names = CryptoFeatureExtractor().feature_names()
        (tmp_path / "features.json").write_text(json.dumps(feature_names))

        # Save Platt params (identity-like: coef=1.0, intercept=0.0)
        (tmp_path / "platt.json").write_text(json.dumps({"coef": 1.0, "intercept": 0.0}))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()
        assert model._platt is not None
        assert model._platt["coef"] == 1.0

        # Make a prediction — Platt should be applied
        meta = _btc_metadata(100_000)
        prices = _make_price_df(100, 100_000.0)
        result = model.predict_full(
            "KXBTC-test",
            meta,
            prices=prices,
            as_of=datetime(2024, 3, 15, tzinfo=UTC),
        )
        assert result["model_type"] == "crypto_ml"
        assert 0.01 <= result["probability"] <= 0.99

    def test_no_platt_file_works(self, tmp_path):
        """Model works without platt.json (no calibration applied)."""
        import xgboost as xgb

        rng = np.random.default_rng(42)
        X = rng.standard_normal((200, 223))
        y = (X[:, 0] > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
        clf.fit(X, y, verbose=False)
        clf.save_model(str(tmp_path / "model.json"))

        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        (tmp_path / "features.json").write_text(
            json.dumps(CryptoFeatureExtractor().feature_names())
        )

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        model.load()
        assert model._platt is None  # No platt.json → no calibration


class TestRegimeMOERouting:
    """Test regime-MOE and regime-conformal routing in predict_full."""

    def test_regime_moe_stacker_init_none(self, model):
        """Default model has no regime-MOE stacker."""
        assert model._regime_moe_stacker is None

    def test_regime_conformal_init_none(self, model):
        """Default model has no regime conformal predictor."""
        assert model._regime_conformal is None

    def test_unload_clears_regime_fields(self, model):
        """Unload should clear regime-MOE and regime-conformal."""
        model.unload()
        assert model._regime_moe_stacker is None
        assert model._regime_conformal is None


class TestCrossAssetCorrelationPropagation:
    """Verify that cross_asset_correlation passes through predict_full."""

    def test_baseline_does_not_include_correlation(self, model):
        """Baseline path should not inject cross_asset_correlation."""
        meta = _btc_metadata(100_000)
        result = model.predict_full("KXBTC-test", meta)
        assert "cross_asset_correlation" not in result

    def test_baseline_with_correlation_context_ignored(self, model):
        """Baseline path ignores cross_asset_correlation (no ML model loaded)."""
        meta = _btc_metadata(100_000)
        result = model.predict_full(
            "KXBTC-test",
            meta,
            cross_asset_correlation=0.85,
        )
        # Baseline path falls through to _predict_baseline which doesn't propagate
        assert result["model_type"] == "crypto_baseline"

    def test_ml_path_propagates_correlation(self, model):
        """ML path should propagate cross_asset_correlation from context."""
        meta = _btc_metadata(100_000)
        # Inject a fake ML result to exercise the ML path
        ml_result = {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "hmm_regime": None,
        }
        model._xgb_model = True  # Truthy sentinel
        model._predict_ml = lambda m, **c: dict(ml_result)

        result = model.predict_full(
            "KXBTC-test",
            meta,
            cross_asset_correlation=0.85,
        )
        assert result["cross_asset_correlation"] == 0.85

    def test_ml_path_no_correlation_when_absent(self, model):
        """ML path should not inject cross_asset_correlation when not in context."""
        meta = _btc_metadata(100_000)
        ml_result = {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "hmm_regime": None,
        }
        model._xgb_model = True
        model._predict_ml = lambda m, **c: dict(ml_result)

        result = model.predict_full("KXBTC-test", meta)
        assert "cross_asset_correlation" not in result


# ===========================================================================
# CorrelationRegimeDetector wiring in predict_full
# ===========================================================================


class TestCorrelationRegimeWiring:
    """CorrelationRegimeDetector feeds correlation_regime into predict_full output."""

    @pytest.fixture()
    def model(self):
        return CryptoPredictionModel()

    def _ml_result(self):
        return {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "hmm_regime": None,
        }

    def test_no_detector_no_regime(self, model):
        """Without a loaded detector, no correlation_regime in output."""
        meta = _btc_metadata(100_000)
        model._xgb_model = True
        model._predict_ml = lambda m, **c: dict(self._ml_result())
        result = model.predict_full(
            "KXBTC-test",
            meta,
            cross_asset_correlation=0.85,
        )
        assert "correlation_regime" not in result
        assert result["cross_asset_correlation"] == 0.85

    def test_detector_populates_regime(self, model):
        """Loaded detector predicts regime from cross_asset_correlation."""
        meta = _btc_metadata(100_000)
        model._xgb_model = True
        model._predict_ml = lambda m, **c: dict(self._ml_result())

        # Inject a mock detector
        mock_detector = MagicMock()
        mock_detector.predict.return_value = 2  # high-corr regime
        model._correlation_regime = mock_detector

        result = model.predict_full(
            "KXBTC-test",
            meta,
            cross_asset_correlation=0.92,
        )
        mock_detector.update.assert_called_once_with(0.92)
        assert result["correlation_regime"] == 2

    def test_detector_not_called_without_correlation(self, model):
        """Detector is not called if cross_asset_correlation absent."""
        meta = _btc_metadata(100_000)
        model._xgb_model = True
        model._predict_ml = lambda m, **c: dict(self._ml_result())

        mock_detector = MagicMock()
        model._correlation_regime = mock_detector

        result = model.predict_full("KXBTC-test", meta)
        mock_detector.update.assert_not_called()
        assert "correlation_regime" not in result


# ===========================================================================
# Spot-provenance refusal (the hardcoded-$97,000 defect)
# ===========================================================================


class TestSpotProvenanceRefusal:
    """``DEFAULT_BTC_PRICE = 97_000.0`` sails through every ``spot <= 0``
    guard, so a missing/unreadable parquet priced a REAL tradeable KXBTCD
    bracket off a hardcoded number. Only ``_spot_live_assets`` provenance
    (already used by the coherent-ladder path) can tell the two apart."""

    @staticmethod
    def _bare() -> CryptoPredictionModel:
        """No explicit spot anywhere — exactly the production construction
        (`CryptoPredictionModel(model_dir=..., interval=...)`)."""
        m = CryptoPredictionModel()
        m.load()
        return m

    def test_hardcoded_default_is_never_live(self):
        m = self._bare()
        assert m._spot_live_assets == set()

    def test_between_abstains_without_live_spot(self):
        m = self._bare()
        result = m._predict_between(_btc_between(95_000, 105_000), implied_vol=0.6)
        assert result["should_trade"] is False
        assert result["probability"] == 0.5
        assert "spot" in result["error"]

    def test_predict_full_between_abstains_without_live_spot(self):
        """End-to-end: the coherent-ladder guard trips, control falls through
        to ``_predict_between`` — which must NOT then price off the default."""
        m = self._bare()
        result = m.predict_full("KXBTC-b", _btc_between(95_000, 105_000))
        assert result["should_trade"] is False
        assert result["probability"] == 0.5

    def test_baseline_abstains_without_live_spot(self):
        m = self._bare()
        result = m._predict_baseline(_btc_metadata(100_000))
        assert result["should_trade"] is False
        assert result["probability"] == 0.5
        assert "spot" in result["error"]

    def test_options_implied_returns_none_without_live_spot(self):
        m = self._bare()
        assert m._get_options_implied_full(_btc_metadata(100_000), {"implied_vol": 0.6}) is None

    def test_explicit_ctor_spot_counts_as_live(self):
        """An operator/test passing an explicit spot IS asserting provenance —
        only the module-level stale default is refused."""
        m = CryptoPredictionModel(btc_price=100_000.0)
        m.load()
        assert "BTC" in m._spot_live_assets
        result = m._predict_between(_btc_between(95_000, 105_000), implied_vol=0.6)
        assert result["should_trade"] is True

    def test_context_spot_price_restores_the_tradeable_path(self):
        m = self._bare()
        result = m.predict_full("KXBTC-b", _btc_between(95_000, 105_000), spot_price=100_000.0)
        assert result["should_trade"] is True
        assert result["spot"] == 100_000.0

    def test_set_spot_price_restores_the_tradeable_path(self):
        m = self._bare()
        m.set_spot_price("BTC", 100_000.0)
        result = m._predict_between(_btc_between(95_000, 105_000), implied_vol=0.6)
        assert result["should_trade"] is True

    def test_lowercase_context_asset_still_registers_live_provenance(self):
        """``predict_full`` stamped provenance under the RAW asset key while
        ``_predict_between`` reads an upper-cased one — a lowercase asset would
        set spot yet still read as non-live."""
        m = self._bare()
        meta = _btc_between(95_000, 105_000)
        meta.extra["asset"] = "btc"
        result = m.predict_full("KXBTC-b", meta, spot_price=100_000.0)
        assert result["should_trade"] is True

    def test_stacker_gets_no_bs_vote_when_baseline_abstains(self):
        """A refused baseline must not be laundered into the expert stack as a
        confident-looking 0.5."""
        m = self._bare()
        m._xgb_model = MagicMock()
        m._feature_names = ["f1"]
        m._predict_ml = lambda meta, **ctx: {  # type: ignore[method-assign]
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "_features": {"f1": 1.0},
        }
        result = m.predict_full("KXBTC-test", _btc_metadata(100_000))
        assert result["bs_prob"] is None

    def test_options_expert_not_unexpected_failure_without_chain_data(self):
        """Options expert must not count as an unexpected failure when no chain
        data (options_summaries / implied_vol) was in context.

        Regression: previously ``_expert_results`` was always seeded with
        ``{"options": None}`` regardless of whether chain data was present.
        Since "options" is never in ``_unavailable_experts`` (which only covers
        artifact-backed _EXPERT_SPECS), it was always counted as an unexpected
        failure in backtest / no-chain contexts — tripping the quality gate's
        ``expert_failures: 1/1 (100% > 50%)`` check on every cycle
        (OPS_TICKET #2907)."""
        from sibyl.domains.crypto.model import _EXPERT_SPECS

        m = self._bare()
        m._xgb_model = MagicMock()
        m._feature_names = ["f1"]
        m._predict_ml = lambda meta, **ctx: {  # type: ignore[method-assign]
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "_features": {"f1": 1.0},
        }
        # Simulate the production state: DL experts have no artifacts so they are
        # "expected unavailable" — only their subdirs differ from "options" (which is
        # computed live, not artifact-backed, and therefore NEVER in _unavailable_experts).
        m._unavailable_experts = {spec.subdir for spec in _EXPERT_SPECS if spec.subdir}

        # No options_summaries, no implied_vol — simulates backtest / no-chain context
        result = m.predict_full("KXBTC-test", _btc_metadata(100_000))
        assert result.get("expert_failures_unexpected", 0) == 0, (
            f"options counted as unexpected failure in no-chain context: {result}"
        )
