"""Factory: weather strategies resolve; weather domain wraps when flag on."""

from __future__ import annotations

import pytest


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


def test_valid_strategies_contains_weather_ensemble():
    """CLI validator must accept the weather ensemble name (else
    `sibyl run --strategy weather_ensemble` is rejected before the factory).

    Full 6-name coverage is canonical in
    test_run_validation.py::test_strategies_include_all_seventeen; this is a
    single representative guard so the wiring suite fails loudly if the
    ensemble name is dropped from the validator."""
    from sibyl.cli import VALID_STRATEGIES

    assert "weather_ensemble" in VALID_STRATEGIES


@pytest.mark.asyncio
async def test_weather_ensemble_pass_through_single_child_signal():
    """A weather_ensemble with pass-through EnsembleConfig must emit a signal
    when exactly ONE of the 5 children returns a signal (the other 4 return []).

    Pass-through condition: min_agreement=0.0 (agreement > 0.0 passes) and
    require_unanimous_edge=False.  This proves 1-of-N is enough."""
    from sibyl.markets.base import MarketData
    from sibyl.trading.signal import Signal
    from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy
    from sibyl.trading.strategy import TradingStrategy

    class _SignalChild(TradingStrategy):
        """Always returns one signal."""

        def __init__(self):
            super().__init__()

        @property
        def name(self) -> str:
            return "signal_child"

        async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
            return [
                Signal(
                    contract_id=contract_id,
                    side="YES",
                    quantity=1,
                    price_cents=45,
                    edge_cents=5,
                    model_prob=0.55,
                    confidence=0.7,
                    strategy="signal_child",
                )
            ]

    class _SilentChild(TradingStrategy):
        """Never returns a signal."""

        def __init__(self, nm):
            super().__init__()
            self._nm = nm

        @property
        def name(self) -> str:
            return self._nm

        async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
            return []

    # One signal child + 4 silent children (mimicking the 5-strategy weather ensemble)
    children = [
        _SignalChild(),
        _SilentChild("s2"),
        _SilentChild("s3"),
        _SilentChild("s4"),
        _SilentChild("s5"),
    ]

    # Pass-through config: any single child's signal clears the vote gate
    ensemble = SignalEnsembleStrategy(
        children,
        config=EnsembleConfig(min_agreement=0.0, require_unanimous_edge=False),
    )

    md = MarketData(
        contract_id="KXHIGH-26JAN15-NY-T45",
        last_price_cents=45,
        yes_bid_cents=44,
        yes_ask_cents=46,
        volume_24h=0,
        open_interest=0,
    )
    signals = await ensemble.on_market_data("KXHIGH-26JAN15-NY-T45", md)

    assert len(signals) == 1, f"Expected 1 signal with pass-through config, got {len(signals)}"
    assert signals[0].contract_id == "KXHIGH-26JAN15-NY-T45"


class _StubForecastSvc:
    """Minimal stand-in so create_live_trader's wrap branch can fire without
    real GFS/HRRR feeds. The wrapper only needs a non-None service +
    optional ``_fetcher`` attribute."""

    _fetcher = None


def test_create_live_trader_wraps_weather_when_feeder_on(monkeypatch):
    """Domain=weather + use_forecast_feeder=True + a forecast service present
    => strategy is wrapped in WeatherStrategyWrapper.

    Clean unit test: paper mode + paper exchange (no network). We monkeypatch
    the plugin's forecast-service accessor because real GFS data is absent in
    CI; the wrap *decision* is what we're verifying."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import SibylConfig
    from sibyl.domains.weather.plugin import WeatherDomainPlugin
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    monkeypatch.setattr(
        WeatherDomainPlugin, "get_forecast_service", lambda self: _StubForecastSvc()
    )

    cfg = SibylConfig()
    assert cfg.strategies.weather.use_forecast_feeder is True
    trader = create_live_trader(
        cfg, strategy="weather_ensemble", domain="weather", exchange="paper", paper=True
    )
    assert isinstance(trader._strategy, WeatherStrategyWrapper)


def test_create_live_trader_no_wrap_when_feeder_off(monkeypatch):
    """Flag off => no wrap even with domain=weather and a service present."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import SibylConfig
    from sibyl.domains.weather.plugin import WeatherDomainPlugin
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    monkeypatch.setattr(
        WeatherDomainPlugin, "get_forecast_service", lambda self: _StubForecastSvc()
    )

    cfg = SibylConfig()
    cfg.strategies.weather.use_forecast_feeder = False
    trader = create_live_trader(
        cfg, strategy="weather_ensemble", domain="weather", exchange="paper", paper=True
    )
    assert not isinstance(trader._strategy, WeatherStrategyWrapper)


def test_create_live_trader_no_wrap_for_non_weather_domain():
    """Non-weather domain => never wrapped, regardless of the feeder flag."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import SibylConfig
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    cfg = SibylConfig()
    trader = create_live_trader(
        cfg, strategy="directional", domain="nfl", exchange="paper", paper=True
    )
    assert not isinstance(trader._strategy, WeatherStrategyWrapper)


@pytest.mark.parametrize("domain", ["crypto,weather", "weather,crypto"])
@pytest.mark.parametrize("strategy", ["directional", "hybrid"])
def test_multi_domain_weather_wrapper_preserves_shadow_attachment(
    monkeypatch, tmp_path, domain, strategy
):
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import DomainConfig, SibylConfig
    from sibyl.domains.weather.plugin import WeatherDomainPlugin
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper
    from sibyl.execution.shadow_forecaster import ShadowForecaster

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(
        WeatherDomainPlugin, "get_forecast_service", lambda self: _StubForecastSvc()
    )
    cfg = SibylConfig(domains={"crypto": DomainConfig(), "weather": DomainConfig()})
    cfg.trader.auto_generate_contracts = False
    cfg.trader.shadow_predictor.enabled = True
    trader = create_live_trader(cfg, strategy=strategy, domain=domain, exchange="paper", paper=True)

    assert isinstance(trader._strategy, WeatherStrategyWrapper)
    forecaster = trader._shadow_forecaster
    assert isinstance(forecaster, ShadowForecaster)
    assert trader._strategy._child._shadow_forecaster is forecaster

    trader.set_shadow_forecaster(None)
    assert trader._strategy._child._shadow_forecaster is None


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["nfl,weather", "weather,nfl"])
async def test_multi_domain_weather_forecast_is_warm_before_scoring(monkeypatch, tmp_path, domain):
    """A cold multi-domain trader must refresh the weather context on its first tick."""
    from sibyl.cli import factory
    from sibyl.config.schema import DomainConfig, SibylConfig
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService
    from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData, forecast_location_basis
    from sibyl.trading.strategy import TradingStrategy

    monkeypatch.chdir(tmp_path)
    cid = "KXHIGHCHI-26SEP16-T75"
    contexts = []

    async def refresh(service, cities=None):
        assert cities == ["CHI"]
        service._forecasts["CHI_2026-09-16"] = ForecastData(
            city="CHI",
            target_date="2026-09-16",
            forecast_high_f=80.0,
            location_basis=forecast_location_basis("CHI"),
            forecast_date="2026-09-15",
        )
        return 1

    class ContextReader(TradingStrategy):
        @property
        def name(self):
            return "context_reader"

        async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
            plugin = self.registry.get_plugin_by_name("weather")
            contexts.append(plugin.get_prediction_context(plugin.get_parser().parse(contract_id)))
            return []

    def strategy(name, config, *, registry=None):
        child = ContextReader()
        child.registry = registry
        return child

    monkeypatch.setattr(WeatherForecastService, "refresh", refresh)
    monkeypatch.setattr(factory, "create_strategy", strategy)
    cfg = SibylConfig(domains={"weather": DomainConfig()})
    cfg.trader.auto_generate_contracts = False
    trader = factory.create_live_trader(cfg, domain=domain, exchange="paper", paper=True)
    await trader._strategy.on_market_data(cid, None)
    assert contexts[0]["forecast_high_f"] == 80.0
