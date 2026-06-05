"""Factory: weather strategies resolve; weather domain wraps when flag on."""

from __future__ import annotations


def test_create_strategy_builds_each_weather_strategy():
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig

    cfg = SibylConfig()
    for name in ("cycle_sniper", "hrrr_override", "tail_harvester", "pair_trader", "precip_timing"):
        strat = create_strategy(name, cfg)
        assert strat is not None


def test_weather_ensemble_is_signal_ensemble_of_five():
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig
    from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

    strat = create_strategy("weather_ensemble", SibylConfig())
    assert isinstance(strat, SignalEnsembleStrategy)
    assert len(strat.strategies) == 5


def test_ensemble_config_loads():
    import tomllib
    from pathlib import Path

    p = Path(__file__).resolve().parents[3] / "configs" / "paper_weather_ensemble.toml"
    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["paper_mode"] is True
    assert cfg["trader"]["domain"] == "weather"


def test_dashboard_registers_weather_ensemble():
    from sibyl.monitoring.ops_dashboard import _PAPER_STATE_REGISTRY

    entry = _PAPER_STATE_REGISTRY.get("paper_weather_ensemble_state.json")
    assert entry is not None and entry[0] == "weather"
