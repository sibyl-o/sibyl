"""[trader.shadow_predictor] config 3-hop (Phase 1, ADR-023, Task 3).

Mirrors the existing MarketBandFilterConfig test conventions
(tests/unit/execution/test_market_band_filter.py): a strict-TOML-load test,
a defaults-off test, and a factory-plumb-through test proving the TOML knob
reaches the running trader (the reconciliation_escalation_threshold dead-knob
precedent — a TOML knob with no LiveTraderConfig twin is silently dead
config).
"""

from __future__ import annotations


def test_shadow_predictor_toml_loads_under_strict(tmp_path):
    """The nested [trader.shadow_predictor] table parses into the typed
    dataclass under strict validation (the CI config-validate gate)."""
    from sibyl.config.loader import load_config
    from sibyl.config.schema import ShadowPredictorConfig

    toml = tmp_path / "shadow.toml"
    toml.write_text(
        """
[trader]
mode = "paper"

[trader.shadow_predictor]
enabled = true
domains = ["crypto"]
"""
    )
    cfg = load_config(toml, strict=True)
    sp = cfg.trader.shadow_predictor
    assert isinstance(sp, ShadowPredictorConfig)
    assert sp.enabled is True
    assert sp.domains == ["crypto"]


def test_shadow_predictor_defaults_off_when_absent(tmp_path):
    from sibyl.config.loader import load_config

    toml = tmp_path / "noshadow.toml"
    toml.write_text('[trader]\nmode = "paper"\n')
    cfg = load_config(toml, strict=True)
    assert cfg.trader.shadow_predictor.enabled is False
    assert cfg.trader.shadow_predictor.domains == ["crypto"]


def test_shadow_predictor_reaches_live_trader_config():
    """[trader.shadow_predictor] must reach the running trader's flat
    LiveTraderConfig fields — the reconciliation_escalation_threshold /
    market_band_filter dead-knob precedent."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import (
        DomainConfig,
        RiskConfig,
        ShadowPredictorConfig,
        SibylConfig,
        TraderConfig,
    )

    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
        trader=TraderConfig(
            mode="paper",
            contract_ids=["KXNFL-26-WIN-KC"],
            shadow_predictor=ShadowPredictorConfig(enabled=True, domains=["crypto", "weather"]),
        ),
    )
    trader = create_live_trader(cfg, paper=True)
    assert trader._config.shadow_predictor_enabled is True
    assert trader._config.shadow_predictor_domains == ["crypto", "weather"]


def test_shadow_predictor_defaults_reach_live_trader_config_when_absent():
    """Absent [trader.shadow_predictor] must not crash the factory build —
    the getattr-guard precedent (older hand-built TraderConfigs)."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import DomainConfig, RiskConfig, SibylConfig, TraderConfig

    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
        trader=TraderConfig(mode="paper", contract_ids=["KXNFL-26-WIN-KC"]),
    )
    trader = create_live_trader(cfg, paper=True)
    assert trader._config.shadow_predictor_enabled is False
    assert trader._config.shadow_predictor_domains == ["crypto"]
    # Disabled by default: no ShadowForecaster is constructed/attached.
    assert trader._shadow_forecaster is None
