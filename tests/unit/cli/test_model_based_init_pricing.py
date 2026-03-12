"""Test model-based initial pricing for paper contracts."""

from unittest.mock import MagicMock, patch

from sibyl.domains.base import ContractMetadata
from sibyl.execution.price_feed import model_init_price


class TestModelInitPrice:
    def test_uses_model_prediction(self):
        """Contracts should be initialized at model probability, not flat 50c."""
        registry = MagicMock()
        metadata = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        registry.parse_contract.return_value = metadata

        model = MagicMock()
        model.predict.return_value = 0.75  # 75% probability
        registry.get_model_for_contract.return_value = model

        price = model_init_price(registry, "KXHIGH-26JAN15-CHI-T35")
        assert price == 75

    def test_no_model_returns_50(self):
        """If no model available, return 50."""
        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={},
        )
        registry.get_model_for_contract.return_value = None

        assert model_init_price(registry, "KXHIGH-26JAN15-CHI-T35") == 50

    def test_unparseable_contract_returns_50(self):
        """If contract can't be parsed, return 50."""
        registry = MagicMock()
        registry.parse_contract.return_value = None

        assert model_init_price(registry, "UNKNOWN-CONTRACT") == 50

    def test_model_exception_returns_50(self):
        """If model.predict() throws, return 50."""
        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={},
        )
        model = MagicMock()
        model.predict.side_effect = RuntimeError("model load failed")
        registry.get_model_for_contract.return_value = model

        assert model_init_price(registry, "KXHIGH-26JAN15-CHI-T35") == 50

    def test_clamps_to_1_99(self):
        """Price clamps to [1, 99] range."""
        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-ABOVE",
            extra={},
        )
        model = MagicMock()
        model.predict.return_value = 0.001  # Nearly zero
        registry.get_model_for_contract.return_value = model

        assert model_init_price(registry, "KXBTC-ABOVE") == 1

    def test_economics_falls_through_to_base_rate(self):
        """Economics contracts use base rates (from get_economics_init_price)
        when model_init_price falls back to 50."""
        # model_init_price returns 50 for economics when model predict fails,
        # but the factory uses get_economics_init_price as the primary for econ.
        # This test verifies model_init_price still works as a fallback.
        registry = MagicMock()
        registry.parse_contract.return_value = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26FEB",
            extra={},
        )
        model = MagicMock()
        model.predict.return_value = 0.62
        registry.get_model_for_contract.return_value = model

        assert model_init_price(registry, "KXCPI-26FEB") == 62
