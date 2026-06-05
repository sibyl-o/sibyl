"""WeatherStrategyWrapper: feeds before delegating; observes contract cities."""

from __future__ import annotations

import pytest


class _Parser:
    def parse(self, cid):
        # "KXHIGHNY-..." -> city NY, date 2026-06-10, type high
        class M:
            extra = {"city": "NY", "target_date": "2026-06-10"}
            contract_type = "high"

        return M() if cid.startswith("KX") else None


class _Plugin:
    def __init__(self):
        self._parser = _Parser()

    def get_parser(self):
        return self._parser


class _Registry:
    def __init__(self):
        self._p = _Plugin()

    def get_plugin_by_name(self, name):
        return self._p if name == "weather" else None


class _Feeder:
    def __init__(self):
        self.calls = []

    async def feed(self, strategies, cities, contracts):
        self.calls.append((list(strategies), set(cities), list(contracts)))


class _Child:
    name = "child"

    def __init__(self):
        self.cycle_started = False
        self.md_calls = []
        self.strategies = [object(), object()]  # looks like an ensemble

    async def on_cycle_start(self, positions=None):
        self.cycle_started = True

    async def on_market_data(self, cid, md, ob=None, pos=None):
        self.md_calls.append(cid)
        return []


@pytest.mark.asyncio
async def test_observes_contracts_then_feeds_before_delegating():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, feeder, reg = _Child(), _Feeder(), _Registry()
    w = WeatherStrategyWrapper(child, feeder, reg)

    # observe a contract via on_market_data
    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    assert "KXHIGHNY-26JUN10-T79" in child.md_calls  # delegated

    # next cycle: feeder.feed runs with the observed city (normalized NY->NYC)
    await w.on_cycle_start(positions=None)
    assert child.cycle_started
    assert len(feeder.calls) == 1
    strategies, cities, contracts = feeder.calls[0]
    assert "NYC" in cities  # normalized
    assert child.strategies[0] in strategies  # ensemble children unwrapped
    assert ("NYC", "2026-06-10", "high") in contracts


@pytest.mark.asyncio
async def test_cold_start_no_observed_contracts_still_safe():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, feeder, reg = _Child(), _Feeder(), _Registry()
    w = WeatherStrategyWrapper(child, feeder, reg)
    await w.on_cycle_start(positions=None)  # no observed contracts yet
    assert feeder.calls and child.cycle_started  # does not crash
