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
