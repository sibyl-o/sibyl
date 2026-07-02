"""WeatherStrategyWrapper: feeds before delegating; observes contract cities."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

# The wrapper drops contracts older than today-2 days (strategy_wrapper.py
# recency cutoff), so the observed target_date must be RECENT relative to the
# run, not a hardcoded calendar date — a fixed date silently ages out and
# red-bars test (domains) once it falls past the cutoff (time-bomb test).
_RECENT_DATE = datetime.now(UTC).date().isoformat()


class _Parser:
    def parse(self, cid):
        # "KXHIGHNY-..." -> city NY, recent date, type high
        class M:
            extra = {"city": "NY", "target_date": _RECENT_DATE}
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
    def __init__(self, *, cold_cities=()):
        self.calls = []
        self.warm_calls = []
        self._cold = set(cold_cities)  # cities whose forecasts are "absent"

    async def feed(self, strategies, cities, contracts):
        self.calls.append((list(strategies), set(cities), list(contracts)))

    async def warm_if_missing(self, norm_city, date):
        self.warm_calls.append((norm_city, date))
        return norm_city in self._cold  # True = refresh attempted (was cold)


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
    assert "NYC" in cities  # normalized city set for refresh
    assert child.strategies[0] in strategies  # ensemble children unwrapped
    # 4-tuple: (raw_city, norm_city, date, contract_type)
    assert ("NY", "NYC", _RECENT_DATE, "high") in contracts


@pytest.mark.asyncio
async def test_cold_start_no_observed_contracts_still_safe():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, feeder, reg = _Child(), _Feeder(), _Registry()
    w = WeatherStrategyWrapper(child, feeder, reg)
    await w.on_cycle_start(positions=None)  # no observed contracts yet
    assert feeder.calls and child.cycle_started  # does not crash


@pytest.mark.asyncio
async def test_wrapper_stores_raw_and_norm_city():
    """_observe must store (raw, norm, date, type) 4-tuples so feeder can
    distinguish which key to use for SERVICE ops vs side-channel dispatch."""
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, feeder, reg = _Child(), _Feeder(), _Registry()
    w = WeatherStrategyWrapper(child, feeder, reg)

    # _Parser returns city="NY" (raw Kalshi code)
    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    await w.on_cycle_start(positions=None)

    _strategies, cities, contracts = feeder.calls[0]
    # cities set must use normalized code (for service refresh)
    assert "NYC" in cities
    assert "NY" not in cities
    # contracts list must carry both raw and normalized codes
    assert len(contracts) == 1
    raw, norm, date, ctype = contracts[0]
    assert raw == "NY", f"expected raw 'NY', got {raw!r}"
    assert norm == "NYC", f"expected norm 'NYC', got {norm!r}"
    assert date == _RECENT_DATE
    assert ctype == "high"


@pytest.mark.asyncio
async def test_unwraps_real_signal_ensemble_to_feed_children():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper
    from sibyl.trading.signal_ensemble import SignalEnsembleStrategy
    from sibyl.trading.strategy import TradingStrategy

    class _Leaf(TradingStrategy):
        def __init__(self, nm):
            super().__init__()
            self._nm = nm
            self.recorded = []
            self.record_forecast = lambda c, h: self.recorded.append((c, h))

        @property
        def name(self):
            return self._nm

        async def on_market_data(self, cid, md, ob=None, pos=None):
            return []

    leaves = [_Leaf("a"), _Leaf("b")]
    ensemble = SignalEnsembleStrategy(leaves)
    feeder, reg = _Feeder(), _Registry()
    w = WeatherStrategyWrapper(ensemble, feeder, reg)
    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    await w.on_cycle_start(positions=None)
    # the feeder must receive the LEAVES, not the ensemble object
    strategies = feeder.calls[0][0]
    assert leaves[0] in strategies and leaves[1] in strategies
    assert ensemble not in strategies


@pytest.mark.asyncio
async def test_cold_start_warms_city_before_child_scores():
    # THE cycle-1 stub bug (live-diagnosed 2026-07-01): the cycle-start feed only
    # refreshes PREVIOUSLY-observed cities, so the first cycle after a restart
    # scored cold and every prediction stubbed no_forecast_data. on_market_data
    # must warm the just-observed city BEFORE delegating to the child.
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, reg = _Child(), _Registry()
    feeder = _Feeder(cold_cities={"NYC"})
    w = WeatherStrategyWrapper(child, feeder, reg)

    class _OrderedChild(_Child):
        def __init__(self, feeder):
            super().__init__()
            self._feeder = feeder
            self.warms_seen_at_score = []

        async def on_market_data(self, cid, md, ob=None, pos=None):
            # capture warm state AT scoring time — the warm must precede us
            self.warms_seen_at_score.append(list(self._feeder.warm_calls))
            return await super().on_market_data(cid, md, ob, pos)

    child = _OrderedChild(feeder)
    w = WeatherStrategyWrapper(child, feeder, reg)
    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    assert feeder.warm_calls == [("NYC", _RECENT_DATE)]
    assert child.warms_seen_at_score == [[("NYC", _RECENT_DATE)]]  # warm BEFORE score


@pytest.mark.asyncio
async def test_warm_attempted_once_per_city_date_per_cycle():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, reg = _Child(), _Registry()
    feeder = _Feeder(cold_cities={"NYC"})
    w = WeatherStrategyWrapper(child, feeder, reg)

    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    await w.on_market_data("KXHIGHNY-26JUN10-T83", object())  # same (city, date)
    assert len(feeder.warm_calls) == 1  # bounded: one attempt per (city, date) per cycle

    # next cycle resets the guard — a still-cold city may warm again
    await w.on_cycle_start(positions=None)
    await w.on_market_data("KXHIGHNY-26JUN10-T85", object())
    assert len(feeder.warm_calls) == 2


@pytest.mark.asyncio
async def test_warm_guard_keyed_by_city_AND_date():
    # 2026-07-02 fix: the guard was keyed by city only, so the FIRST observed date
    # consumed the city's single attempt and a second contract on a DIFFERENT
    # (still-cold) date for the same city stubbed no_forecast_data all cycle.
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    d1 = _RECENT_DATE
    d2 = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()

    class _TwoDateParser:
        def parse(self, cid):
            date = d2 if cid.endswith("-D2") else d1

            class M:
                extra = {"city": "NY", "target_date": date}
                contract_type = "high"

            return M() if cid.startswith("KX") else None

    class _TwoDatePlugin:
        def get_parser(self):
            return _TwoDateParser()

    class _TwoDateRegistry:
        def get_plugin_by_name(self, name):
            return _TwoDatePlugin() if name == "weather" else None

    child = _Child()
    feeder = _Feeder(cold_cities={"NYC"})
    w = WeatherStrategyWrapper(child, feeder, _TwoDateRegistry())

    await w.on_market_data("KXHIGHNY-T79", object())  # date d1
    await w.on_market_data("KXHIGHNY-T79-D2", object())  # SAME city, date d2
    assert feeder.warm_calls == [("NYC", d1), ("NYC", d2)]  # both dates warmed
    # ...but a repeat of an already-attempted (city, date) is still bounded.
    await w.on_market_data("KXHIGHNY-T83", object())  # d1 again
    assert len(feeder.warm_calls) == 2


@pytest.mark.asyncio
async def test_warm_failure_never_blocks_child_scoring():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    class _BoomFeeder(_Feeder):
        async def warm_if_missing(self, norm_city, date):
            raise RuntimeError("api down")

    child, reg = _Child(), _Registry()
    w = WeatherStrategyWrapper(child, _BoomFeeder(), reg)
    await w.on_market_data("KXHIGHNY-26JUN10-T79", object())
    assert "KXHIGHNY-26JUN10-T79" in child.md_calls  # delegated despite the failure
