"""Tests for crypto baseline prediction model."""

from __future__ import annotations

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
        """price_below is complement of price_above."""
        meta_above = _btc_metadata(100_000, direction="above")
        meta_below = _btc_metadata(100_000, direction="below")
        prob_above = model.predict_full("KXBTC-test", meta_above)["probability"]
        prob_below = model.predict_full("KXBTC-test", meta_below)["probability"]
        assert prob_above + prob_below == pytest.approx(1.0, abs=0.02)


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
            extra={"asset": "BTC", "strike": 100_000,
                   "expiry_year": 2027, "expiry_month": 1, "expiry_day": 1},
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
