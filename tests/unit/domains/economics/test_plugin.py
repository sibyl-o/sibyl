"""Tests for economics domain plugin."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.plugin import EconomicsDomainPlugin


@pytest.fixture
def plugin():
    return EconomicsDomainPlugin()


def _make_macro() -> dict[str, pd.DataFrame]:
    """Create synthetic macro data."""
    n = 30
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [5.33] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [4.5] * n}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [4.2] * n}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [18.0] * n}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [104.0] * n}),
    }


class TestPluginBasics:
    def test_name(self, plugin):
        assert plugin.name == "economics"

    def test_get_parser(self, plugin):
        parser = plugin.get_parser()
        assert parser.can_handle("KXCPI-26FEB")
        assert parser.can_handle("KXRATECUTCOUNT-26DEC31")

    def test_get_model(self, plugin):
        model = plugin.get_model()
        assert model is not None

    def test_model_cached(self, plugin):
        """get_model() should return the same instance."""
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2


class TestPredictionContext:
    def test_context_with_macro(self):
        macro = _make_macro()
        plugin = EconomicsDomainPlugin(macro_data=macro)
        meta = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26FEB",
            extra={"indicator": "CPI"},
        )
        ctx = plugin.get_prediction_context(meta)

        assert "as_of" in ctx
        assert "macro" in ctx
        assert ctx["macro"] is macro

    def test_context_without_macro(self, plugin):
        meta = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26FEB",
            extra={"indicator": "CPI"},
        )
        ctx = plugin.get_prediction_context(meta)

        assert "as_of" in ctx
        assert "macro" not in ctx

    def test_set_macro_data(self, plugin):
        macro = _make_macro()
        plugin.set_macro_data(macro)
        meta = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26FEB",
            extra={"indicator": "CPI"},
        )
        ctx = plugin.get_prediction_context(meta)
        assert "macro" in ctx


class TestConfigure:
    def test_configure_resets_model(self, plugin):
        m1 = plugin.get_model()
        plugin.configure({"model_dir": "/tmp/test"})
        m2 = plugin.get_model()
        assert m1 is not m2

    def test_prior_value_passed_through(self):
        plugin = EconomicsDomainPlugin(config={"prior_cpi": 3.1})
        meta = ContractMetadata(
            domain="economics",
            contract_type="cpi",
            raw_id="KXCPI-26FEB",
            extra={"indicator": "CPI"},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx["prior_value"] == 3.1
