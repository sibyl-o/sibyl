"""_wire_economics_macro must loudly warn when macro ends up empty.

Regression guard: previously, when the macro parquet was empty AND FRED_API_KEY
was unset, the function silently no-op'd — so the economics model scored every
macro contract at the neutral 0.5/confidence-0 no-edge stub with no log at all.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pandas as pd

from sibyl.cli.factory import _wire_economics_macro


def _registry_with_econ_plugin() -> tuple[MagicMock, MagicMock]:
    registry = MagicMock()
    plugin = MagicMock()
    registry._plugins = {"economics": plugin}
    return registry, plugin


def _config_no_override() -> MagicMock:
    config = MagicMock()
    config.domains.get.return_value = None  # no economics data_dir override
    return config


def test_warns_loudly_when_macro_empty(monkeypatch, caplog) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)  # no live FRED fallback
    registry, plugin = _registry_with_econ_plugin()

    empty_store = MagicMock()
    empty_store.load_macro.return_value = pd.DataFrame()  # every series empty

    with (
        patch("sibyl.domains.crypto.data.store.CryptoDataStore", return_value=empty_store),
        caplog.at_level(logging.WARNING),
    ):
        _wire_economics_macro(registry, _config_no_override())

    assert any("economics macro is EMPTY" in r.message for r in caplog.records), (
        "expected a loud warning when macro cannot be loaded"
    )
    plugin.set_macro_data.assert_not_called()  # nothing injected when empty


def test_no_warning_and_sets_when_macro_present(monkeypatch, caplog) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    registry, plugin = _registry_with_econ_plugin()

    store = MagicMock()
    store.load_macro.return_value = pd.DataFrame({"timestamp": [1], "value": [2.0]})

    with (
        patch("sibyl.domains.crypto.data.store.CryptoDataStore", return_value=store),
        caplog.at_level(logging.WARNING),
    ):
        _wire_economics_macro(registry, _config_no_override())

    plugin.set_macro_data.assert_called_once()
    assert not any("economics macro is EMPTY" in r.message for r in caplog.records)
