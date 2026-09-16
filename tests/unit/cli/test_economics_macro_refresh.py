"""Factory-installed economics context must see newly ingested macro data."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from sibyl.cli.factory import _wire_economics_macro
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.plugin import EconomicsDomainPlugin
from sibyl.domains.shared.macro_provider import MacroDataProvider


@pytest.fixture
def quiet_plugin(monkeypatch):
    monkeypatch.setattr(EconomicsDomainPlugin, "_init_data_fetchers", lambda self: None)
    from sibyl.domains.shared.cross_domain_signals import CrossDomainSignalProvider

    for name in (
        "get_aggregate_earnings_surprise",
        "get_crypto_vol_spillover",
        "get_crypto_fear_greed",
        "get_aggregate_analyst_sentiment",
    ):
        monkeypatch.setattr(CrossDomainSignalProvider, name, lambda *args, **kwargs: None)
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    return EconomicsDomainPlugin()


def _write(path, series, value):
    pd.DataFrame({"timestamp": [datetime(2026, 9, 1, tzinfo=UTC)], "value": [value]}).to_parquet(
        path / f"macro_{series}.parquet"
    )


def test_factory_refreshes_the_snapshot_and_nowcast_after_provider_ttl(
    tmp_path, quiet_plugin, monkeypatch
):
    import sibyl.domains.shared.macro_provider as provider_module

    clock = [100.0]
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: clock[0])
    _write(tmp_path, "DFF", 4.5)
    _write(tmp_path, "DCOILBRENTEU", 70.0)
    config = SimpleNamespace(
        domains={"economics": SimpleNamespace(extra={"data_dir": str(tmp_path)})}
    )
    _wire_economics_macro(SimpleNamespace(_plugins={"economics": quiet_plugin}), config)
    seen = []
    quiet_plugin._nowcast_fetcher = SimpleNamespace(
        get_all_with_fallback=lambda *, macro: seen.append(macro) or {}
    )
    meta = EconomicsContractParser().parse("KXRATECUTCOUNT-26DEC31-T1")
    first = quiet_plugin.get_prediction_context(meta)["macro"]
    _write(tmp_path, "DFF", 4.25)
    _write(tmp_path, "DCOILBRENTEU", 80.0)
    assert quiet_plugin.get_prediction_context(meta)["macro"]["DFF"].value.iloc[-1] == 4.5
    clock[0] += 14401
    current = quiet_plugin.get_prediction_context(meta)["macro"]
    assert current["DFF"].value.iloc[-1] == 4.25
    assert current["DCOILBRENTEU"].value.iloc[-1] == 80.0
    assert seen[-1] is current and current is not first


def test_empty_startup_recovers_on_later_ingest(tmp_path, quiet_plugin, monkeypatch):
    import sibyl.domains.shared.macro_provider as provider_module

    clock = [100.0]
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: clock[0])
    config = SimpleNamespace(
        domains={"economics": SimpleNamespace(extra={"data_dir": str(tmp_path)})}
    )
    _wire_economics_macro(SimpleNamespace(_plugins={"economics": quiet_plugin}), config)
    meta = EconomicsContractParser().parse("KXRATECUTCOUNT-26DEC31-T1")
    assert not quiet_plugin.get_prediction_context(meta).get("macro")
    _write(tmp_path, "DFF", 4.25)
    clock[0] += 14401
    assert quiet_plugin.get_prediction_context(meta)["macro"]["DFF"].value.iloc[-1] == 4.25


def test_optional_series_do_not_mutate_the_shared_default(tmp_path):
    _write(tmp_path, "DCOILBRENTEU", 70.0)
    extended = MacroDataProvider(tmp_path, series_ids=["DCOILBRENTEU"])
    assert "DCOILBRENTEU" in extended.load()
    assert "DCOILBRENTEU" not in MacroDataProvider(tmp_path).load()
