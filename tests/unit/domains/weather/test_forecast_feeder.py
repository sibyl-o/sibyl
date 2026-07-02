"""WeatherForecastFeeder: refresh + snapshot/shift + duck-typed side-channels."""

from __future__ import annotations

import pytest


class _FC:
    def __init__(self, high):
        self.forecast_high_f = high
        self.forecast_low_f = None


class _Svc:
    """Fake WeatherForecastService: refresh() bumps highs by +2F."""

    def __init__(self):
        self._highs = {("NYC", "2026-06-10"): 80.0, ("CHI", "2026-06-10"): 70.0}
        self.refresh_calls: list[list[str]] = []

    def get_forecast(self, city, date):
        h = self._highs.get((city, date))
        return _FC(h) if h is not None else None

    async def refresh(self, cities=None):
        self.refresh_calls.append(list(cities or []))
        for k in list(self._highs):
            self._highs[k] += 2.0
        return len(self._highs)


class _Fetcher:
    async def fetch_hourly_precip(self, city, date):
        return [0.1, 0.2, 0.0]


class _Child:
    """Records every side-channel call; emits nothing."""

    def __init__(self, *, supports):
        self.recorded, self.shifts, self.precip = [], [], []
        if "record" in supports:
            self.record_forecast = lambda c, h: self.recorded.append((c, h))
        if "shifts" in supports:
            self.update_shifts = lambda s, d: self.shifts.append((dict(s), d))
        if "precip" in supports:
            self.set_hourly_precip = lambda c, d, h: self.precip.append((c, d, list(h)))


@pytest.mark.asyncio
async def test_feed_refreshes_and_dispatches_side_channels():
    """Smoke: refresh fires, record_forecast fires (raw city), precip fires (raw city)."""
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    child = _Child(supports={"record", "shifts", "precip"})
    # 4-tuple: (raw_city, norm_city, date, contract_type)
    contracts = [
        ("NYC", "NYC", "2026-06-10", "high"),  # DEN/ATL/BOS/SEA/STL pass-through
        ("CHI", "CHI", "2026-06-10", "precipitation"),  # same here (already canonical)
    ]

    # First feed: no prior snapshot -> record_forecast fires, no shift yet.
    await feeder.feed([child], cities={"NYC", "CHI"}, contracts=contracts)
    assert svc.refresh_calls == [["CHI", "NYC"]]  # sorted cities
    assert ("NYC", 82.0) in child.recorded  # post-refresh high, raw city
    assert child.precip == [("CHI", "2026-06-10", [0.1, 0.2, 0.0])]  # precip-only, raw city

    # Second feed: prior snapshot exists -> shift delta = +2F per city.
    await feeder.feed([child], cities={"NYC", "CHI"}, contracts=contracts)
    assert any(d == "2026-06-10" and s.get("NYC") == 2.0 for s, d in child.shifts)


@pytest.mark.asyncio
async def test_feed_skips_unsupported_children_and_missing_forecasts():
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    plain = _Child(supports=set())  # no side-channels -> must not error
    await feeder.feed([plain], cities={"NYC"}, contracts=[("NY", "NYC", "2026-06-10", "high")])
    # unknown (city,date) -> no forecast -> no crash
    await feeder.feed([plain], cities={"DEN"}, contracts=[("DEN", "DEN", "2026-01-01", "high")])


@pytest.mark.asyncio
async def test_feed_refresh_uses_norm_city_side_channels_use_raw():
    """SERVICE ops use the NORMALIZED (CITY_COORDS) key; side-channel dispatches
    use the RAW Kalshi code so strategies (which key by raw) get a cache hit."""
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    child = _Child(supports={"record", "shifts", "precip"})

    # "NY" is the raw Kalshi code; "NYC" is the CITY_COORDS key the service uses.
    contracts = [
        ("NY", "NYC", "2026-06-10", "high"),
        ("CH", "CHI", "2026-06-10", "precipitation"),
    ]
    cities = {"NYC", "CHI"}  # norm set for refresh

    await feeder.feed([child], cities=cities, contracts=contracts)

    # refresh must be called with normalized keys
    assert "NYC" in svc.refresh_calls[0]
    assert "CHI" in svc.refresh_calls[0]

    # record_forecast must use RAW code ("NY", "CH") not normalized
    raw_cities_recorded = {r[0] for r in child.recorded}
    assert "NY" in raw_cities_recorded, (
        "record_forecast should be called with raw city 'NY', not normalized 'NYC'"
    )
    # normalized code must NOT appear in record_forecast calls
    assert "NYC" not in raw_cities_recorded, (
        "record_forecast must dispatch raw city, not CITY_COORDS key"
    )

    # set_hourly_precip must use RAW code for the city arg
    precip_cities = {p[0] for p in child.precip}
    assert "CH" in precip_cities, "set_hourly_precip should use raw city 'CH', not 'CHI'"
    assert "CHI" not in precip_cities, (
        "set_hourly_precip must dispatch raw city, not CITY_COORDS key"
    )


@pytest.mark.asyncio
async def test_feed_shift_deltas_keyed_by_raw_city():
    """update_shifts dict keys must be the RAW city code."""
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    child = _Child(supports={"shifts"})
    contracts = [("NY", "NYC", "2026-06-10", "high")]
    cities = {"NYC"}

    # First feed: primes _prev_highs
    await feeder.feed([child], cities=cities, contracts=contracts)
    # Second feed: shift should fire
    await feeder.feed([child], cities=cities, contracts=contracts)

    # At least one shift dict must be keyed by raw "NY"
    assert any("NY" in s for s, _d in child.shifts), (
        "update_shifts dict should be keyed by raw city 'NY', not 'NYC'"
    )


@pytest.mark.asyncio
async def test_warm_if_missing_refreshes_absent_city():
    # Cold-start warm-up (2026-07-01): a (city, date) with no cached forecast
    # triggers a TARGETED single-city refresh — never the full CITY_COORDS blast.
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()  # has NYC/CHI for 2026-06-10 only
    feeder = WeatherForecastFeeder(svc)
    warmed = await feeder.warm_if_missing("DEN", "2026-06-10")
    assert warmed is True
    assert svc.refresh_calls == [["DEN"]]


@pytest.mark.asyncio
async def test_warm_if_missing_noop_when_cache_warm():
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc)
    warmed = await feeder.warm_if_missing("NYC", "2026-06-10")
    assert warmed is False
    assert svc.refresh_calls == []


@pytest.mark.asyncio
async def test_warm_if_missing_swallows_refresh_failure():
    # Best-effort: a down forecast API must never wedge the scoring path.
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    class _BoomSvc(_Svc):
        async def refresh(self, cities=None):
            raise RuntimeError("api down")

    feeder = WeatherForecastFeeder(_BoomSvc())
    warmed = await feeder.warm_if_missing("DEN", "2026-06-10")
    assert warmed is True  # attempted (miss), failure swallowed


class _HorizonSvc(_Svc):
    """Fake service exposing the refresh horizon (like WeatherForecastService)."""

    horizon_days = 7


@pytest.mark.asyncio
async def test_warm_if_missing_skips_date_beyond_refresh_horizon():
    # Horizon guard (2026-07-02): refresh() only fetches today..today+horizon-1,
    # so a contract dated beyond that can NEVER be warmed — attempting it fired a
    # futile full-city refresh EVERY cycle. Skip (no refresh), return False.
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _HorizonSvc()
    feeder = WeatherForecastFeeder(svc)
    beyond = (datetime.now(UTC).date() + timedelta(days=svc.horizon_days)).isoformat()
    warmed = await feeder.warm_if_missing("DEN", beyond)
    assert warmed is False
    assert svc.refresh_calls == []  # never attempted — cannot be warmed


@pytest.mark.asyncio
async def test_warm_if_missing_warms_date_inside_refresh_horizon():
    # The LAST refreshable day (today + horizon - 1) still warms.
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _HorizonSvc()
    feeder = WeatherForecastFeeder(svc)
    last_ok = (datetime.now(UTC).date() + timedelta(days=svc.horizon_days - 1)).isoformat()
    warmed = await feeder.warm_if_missing("DEN", last_ok)
    assert warmed is True
    assert svc.refresh_calls == [["DEN"]]


@pytest.mark.asyncio
async def test_warm_if_missing_no_horizon_attribute_keeps_old_behavior():
    # A service without horizon_days (older fakes / duck-typed injectables) keeps
    # the always-attempt behavior — the guard is fail-open.
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()  # no horizon_days
    feeder = WeatherForecastFeeder(svc)
    far = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    warmed = await feeder.warm_if_missing("DEN", far)
    assert warmed is True
    assert svc.refresh_calls == [["DEN"]]


@pytest.mark.asyncio
async def test_warm_if_missing_unparseable_date_attempts_anyway():
    # Fail-open: an unparseable date must not be silently dropped by the guard.
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _HorizonSvc()
    feeder = WeatherForecastFeeder(svc)
    warmed = await feeder.warm_if_missing("DEN", "not-a-date")
    assert warmed is True
    assert svc.refresh_calls == [["DEN"]]
