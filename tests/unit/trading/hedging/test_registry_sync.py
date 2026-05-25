"""Tests for deep-hedger policy registry registration."""

from __future__ import annotations

from sibyl.models.registry import ModelRegistry
from sibyl.trading.hedging.registry_sync import register_hedger_policy

_EVAL = {"nn_cvar_95": 800.0, "analytical_cvar_95": 1000.0, "improvement_pct": 20.0}


def test_registers_promoted_as_shadow_production(tmp_path) -> None:
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    ok = register_hedger_policy(
        "BTC",
        eval_report=_EVAL,
        promoted=True,
        prod_weights_path="models/deep_hedge/BTC/hedge_weights.json",
        calibration_source="realized_and_term",
        registry=reg,
    )
    assert ok is True
    entry = reg.get("deep_hedger_btc")
    assert entry is not None
    assert entry.status == "shadow_production"
    assert entry.domain == "hedging"
    assert "BTC" in entry.assets
    assert entry.metrics["improvement_pct"] == 20.0
    assert "hedge_policy" in entry.metrics["tags"]


def test_registers_held_as_experimental(tmp_path) -> None:
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    register_hedger_policy(
        "SPY",
        eval_report=_EVAL,
        promoted=False,
        prod_weights_path="models/deep_hedge/SPY/hedge_weights.json",
        calibration_source="preset_fallback",
        registry=reg,
    )
    entry = reg.get("deep_hedger_spy")
    assert entry is not None
    assert entry.status == "experimental"


def test_round_trips_through_json(tmp_path) -> None:
    path = tmp_path / "registry.json"
    reg = ModelRegistry(path=path, backend="json")
    register_hedger_policy(
        "ETH",
        eval_report=_EVAL,
        promoted=True,
        prod_weights_path="models/deep_hedge/ETH/hedge_weights.json",
        calibration_source="term_only",
        registry=reg,
    )
    # Re-load from disk → entry persisted.
    reloaded = ModelRegistry(path=path, backend="json")
    assert reloaded.get("deep_hedger_eth") is not None
