# Workstream C — Wire Dormant Weather Strategies + Forecast Feeder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the 5 dormant weather `TradingStrategy` subclasses trade in paper by (a) building the missing `WeatherForecastFeeder` that calls `WeatherForecastService.refresh()` + feeds per-cycle side-channels, (b) a `WeatherStrategyWrapper` that drives the feeder before delegating, wired into both the new ensemble book and the existing directional book via a config flag.

**Architecture:** A reusable feeder (refresh + snapshot/shift + duck-typed side-channel dispatch + city normalization + existing `fetch_hourly_precip`) + a `TradingStrategy` wrapper that runs the feeder in `on_cycle_start` and accumulates the city universe from observed `on_market_data` contracts. The factory wraps any weather strategy in `create_live_trader` when `use_forecast_feeder` is on.

**Tech Stack:** Python 3.13 async, pytest/ruff/mypy. New files in `src/sibyl/domains/weather/`, wiring in `src/sibyl/cli/factory.py` + `src/sibyl/config/schema.py`, config + systemd.

**Branch:** `claude/ws-c-weather-strategies-2026-06-04` (off `main`; spec: `docs/superpowers/specs/2026-06-04-workstream-c-weather-strategies-design.md`).

**Verified source signatures (match these exactly):**
- `WeatherForecastService.refresh(self, cities: list[str] | None = None) -> int` (`forecast_service.py:71`); `get_forecast(city, target_date) -> ForecastData | None` (`.forecast_high_f: float | None`).
- `OpenMeteoFetcher.fetch_hourly_precip(city, target_date) -> list[float]` (`openmeteo_fetcher.py:239`); `CITY_COORDS` (15 airport codes, `openmeteo_fetcher.py:34`).
- `WeatherDomainPlugin._forecast_service` (`plugin.py:44`), `get_parser() -> WeatherContractParser` (`plugin.py:55`). `DomainRegistry.get_plugin_by_name(domain) -> DomainPlugin | None` (`registry.py:85`).
- `WeatherContractParser.parse(contract_id) -> ContractMetadata | None` with `.extra["city"]`, `.extra["target_date"]`, `.contract_type` (e.g. `"precipitation"`).
- ABC: `async on_market_data(self, contract_id, market_data, orderbook=None, positions=None) -> list[Signal]`; `async on_cycle_start(self, positions=None) -> None`; `async generate_cycle_signals(self, positions=None, equity_cents=None) -> list[Signal]`; `name` abstract property; `update_bankroll`, `on_fill`, `on_start`, `on_stop`.
- `SignalEnsembleStrategy(strategies: list[TradingStrategy], config: EnsembleConfig | None = None)` (`signal_ensemble.py:63`), needs ≥2 children; exposes `.strategies`.
- Strategy constructors (all `(config=None, *, registry=None)`): `CycleSniperStrategy`/`CycleSniperConfig` (`cycle_sniper.py`), `HRROverrideStrategy`/`HRROverrideConfig` (`hrrr_override.py`), `EnsembleTailHarvester`/`TailHarvesterConfig` (`tail_harvester.py`), `CrossCityPairTrader`/`CrossCityPairConfig` (`pair_trader.py`), `PrecipTimingScanner`/`PrecipTimingConfig` (`precip_timing.py`).
- `create_strategy(name, config, registry=None)` futures branch at `factory.py:1010`, unknown-strategy `raise ValueError` at `factory.py:1049-1050`; `create_live_trader` calls `create_strategy` at `factory.py:2187`.

---

## File Structure

**Create:**
- `src/sibyl/domains/weather/city_codes.py` — compact-Kalshi→`CITY_COORDS` normalization.
- `src/sibyl/domains/weather/forecast_feeder.py` — `WeatherForecastFeeder`.
- `src/sibyl/domains/weather/strategy_wrapper.py` — `WeatherStrategyWrapper`.
- `configs/paper_weather_ensemble.toml`, `deploy/systemd-user/sibyl-paper-weather-ensemble.service`.
- Tests: `tests/unit/domains/weather/test_city_codes.py`, `test_forecast_feeder.py`, `test_strategy_wrapper.py`, `tests/unit/cli/test_weather_strategy_wiring.py`.

**Modify:**
- `src/sibyl/domains/weather/plugin.py` (public `forecast_service` accessor).
- `src/sibyl/cli/factory.py` (5 + `weather_ensemble` branches; wrap in `create_live_trader`).
- `src/sibyl/config/schema.py` (`use_forecast_feeder` flag).
- `src/sibyl/monitoring/ops_dashboard.py` (dashboard registry line).

---

## Task 1: City-code normalization

**Files:** Create `src/sibyl/domains/weather/city_codes.py`; Test `tests/unit/domains/weather/test_city_codes.py`

- [ ] **Step 1: Discover the authoritative city set**

Run (lists Kalshi weather series + the cities the parser produces, to build the map):
```bash
cd /Users/dro/rice/sibyl/.claude/worktrees/golden-hatching-cocke
unset VIRTUAL_ENV && uv run python - <<'PY'
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS
print("CITY_COORDS keys:", sorted(CITY_COORDS))
PY
grep -nA25 '_WEATHER_SERIES = \[' src/sibyl/cli/factory.py | head -40
```
Note the `CITY_COORDS` keys and which Kalshi series/cities exist. Build `_COMPACT_TO_COORDS` to map every Kalshi weather city code (compact 2-letter forms like `NY`,`CH`,`LA` + any others in `_WEATHER_SERIES`) to its `CITY_COORDS` key. Codes already equal to a `CITY_COORDS` key pass through.

- [ ] **Step 2: Write the failing test**

Create `tests/unit/domains/weather/test_city_codes.py`:
```python
"""Compact Kalshi city codes must normalize to OpenMeteo CITY_COORDS keys."""

from __future__ import annotations

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS


def test_canonical_codes_pass_through():
    for code in CITY_COORDS:
        assert normalize_city(code) == code


def test_compact_codes_map_into_city_coords():
    # Compact Kalshi forms (KXHIGHNY -> "NY", KXHIGHCH -> "CH")
    assert normalize_city("NY") == "NYC"
    assert normalize_city("CH") == "CHI"
    assert normalize_city("LA") == "LAX"
    # case-insensitive
    assert normalize_city("ny") == "NYC"


def test_every_known_compact_code_resolves():
    from sibyl.domains.weather.city_codes import _COMPACT_TO_COORDS

    for code, canon in _COMPACT_TO_COORDS.items():
        assert canon in CITY_COORDS, f"{code}->{canon} not a CITY_COORDS key"


def test_unknown_city_returns_none():
    assert normalize_city("ZZ") is None
```

- [ ] **Step 3: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_city_codes.py -q`
Expected: FAIL — module not found.

- [ ] **Step 4: Implement `city_codes.py`**

Create `src/sibyl/domains/weather/city_codes.py` (fill `_COMPACT_TO_COORDS` from Step 1; the example below covers the known compact forms — extend to every Kalshi weather city):
```python
"""Normalize Kalshi weather city codes to OpenMeteo CITY_COORDS keys.

Kalshi's compact contract IDs embed a short city code (KXHIGHNY -> "NY") that
does NOT match the airport-code keys used by CITY_COORDS ("NYC"). This maps
compact codes to canonical keys; codes already canonical pass through.
"""

from __future__ import annotations

from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS

# Compact Kalshi code -> CITY_COORDS canonical key. Extend to cover every
# Kalshi weather city (derive from _WEATHER_SERIES in cli/factory.py).
_COMPACT_TO_COORDS: dict[str, str] = {
    "NY": "NYC",
    "CH": "CHI",
    "LA": "LAX",
    "MI": "MIA",
    "PH": "PHX",
    "AU": "ATL",  # adjust per real Kalshi codes discovered in Step 1
}


def normalize_city(code: str | None) -> str | None:
    """Return the CITY_COORDS key for a Kalshi city code, or None if unknown."""
    if not code:
        return None
    c = code.upper()
    if c in CITY_COORDS:
        return c
    return _COMPACT_TO_COORDS.get(c)
```
**Important:** Step 1's discovery is authoritative — replace the example map with the real Kalshi codes so `test_every_known_compact_code_resolves` and the wiring actually cover production contracts. A city that can't be normalized is intentionally `None` (caller skips it, fail-safe).

- [ ] **Step 5: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_city_codes.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/domains/weather/city_codes.py tests/unit/domains/weather/test_city_codes.py
git commit -m "feat(weather): add Kalshi->CITY_COORDS city-code normalization"
```

---

## Task 2: WeatherForecastFeeder

**Files:** Create `src/sibyl/domains/weather/forecast_feeder.py`; Test `tests/unit/domains/weather/test_forecast_feeder.py`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/domains/weather/test_forecast_feeder.py`:
```python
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
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    child = _Child(supports={"record", "shifts", "precip"})
    contracts = [("NYC", "2026-06-10", "high"), ("CHI", "2026-06-10", "precipitation")]

    # First feed: no prior snapshot -> record_forecast fires, no shift yet.
    await feeder.feed([child], cities={"NYC", "CHI"}, contracts=contracts)
    assert svc.refresh_calls == [["CHI", "NYC"]]              # sorted cities
    assert ("NYC", 82.0) in child.recorded                    # post-refresh high
    assert child.precip == [("CHI", "2026-06-10", [0.1, 0.2, 0.0])]  # precip-only

    # Second feed: prior snapshot exists -> shift delta = +2F per city.
    await feeder.feed([child], cities={"NYC", "CHI"}, contracts=contracts)
    assert any(d == "2026-06-10" and s.get("NYC") == 2.0 for s, d in child.shifts)


@pytest.mark.asyncio
async def test_feed_skips_unsupported_children_and_missing_forecasts():
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder

    svc = _Svc()
    feeder = WeatherForecastFeeder(svc, fetcher=_Fetcher())
    plain = _Child(supports=set())  # no side-channels -> must not error
    await feeder.feed([plain], cities={"NYC"}, contracts=[("NYC", "2026-06-10", "high")])
    # unknown (city,date) -> no forecast -> no crash
    await feeder.feed([plain], cities={"DEN"}, contracts=[("DEN", "2026-01-01", "high")])
```
(If the repo's pytest needs an asyncio marker config, mirror an existing `@pytest.mark.asyncio` test — `grep -rl "pytest.mark.asyncio" tests/unit/domains/weather` to confirm the plugin/mode.)

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_forecast_feeder.py -q`
Expected: FAIL — module not found.

- [ ] **Step 3: Implement `forecast_feeder.py`**

Create `src/sibyl/domains/weather/forecast_feeder.py`:
```python
"""Per-cycle weather forecast feeder.

Closes the gap that leaves weather strategies dormant: nothing in production
calls WeatherForecastService.refresh(), so the plugin context (and every
strategy reading it) is empty. This feeder is the missing driver. It also
pushes the per-cycle side-channels the side-channel strategies need
(record_forecast / update_shifts / set_hourly_precip), dispatched by
duck-typing so it is strategy-agnostic.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class WeatherForecastFeeder:
    def __init__(self, forecast_service: Any, *, fetcher: Any | None = None) -> None:
        self._svc = forecast_service
        self._fetcher = fetcher
        # (city, date) -> previous-run forecast high, for shift deltas
        self._prev_highs: dict[tuple[str, str], float] = {}

    async def feed(
        self,
        strategies: list[Any],
        cities: set[str],
        contracts: list[tuple[str, str, str]],  # (city, date, contract_type)
    ) -> None:
        # 1. snapshot current highs BEFORE refresh (for inter-run deltas)
        keys = {(c, d) for (c, d, _t) in contracts}
        snapshot: dict[tuple[str, str], float] = {}
        for city, date in keys:
            fc = self._svc.get_forecast(city, date)
            if fc is not None and fc.forecast_high_f is not None:
                snapshot[(city, date)] = fc.forecast_high_f

        # 2. THE missing call — populate the cache for these cities
        if cities:
            try:
                await self._svc.refresh(sorted(cities))
            except Exception:  # noqa: BLE001 — refresh is best-effort; never wedge the cycle
                logger.exception("weather forecast refresh failed")

        # 3-5. push side-channels per contract; accumulate shift deltas by date
        shifts_by_date: dict[str, dict[str, float]] = {}
        for city, date, ctype in contracts:
            fc = self._svc.get_forecast(city, date)
            high = fc.forecast_high_f if fc is not None else None
            if high is not None:
                self._dispatch(strategies, "record_forecast", city, high)
                prev = snapshot.get((city, date), self._prev_highs.get((city, date)))
                if prev is not None:
                    shifts_by_date.setdefault(date, {})[city] = high - prev
                self._prev_highs[(city, date)] = high
            if ctype == "precipitation" and self._fetcher is not None:
                try:
                    hourly = await self._fetcher.fetch_hourly_precip(city, date)
                except Exception:  # noqa: BLE001
                    hourly = []
                if hourly:
                    self._dispatch(strategies, "set_hourly_precip", city, date, hourly)

        for date, city_shifts in shifts_by_date.items():
            self._dispatch(strategies, "update_shifts", city_shifts, date)

    @staticmethod
    def _dispatch(strategies: list[Any], method: str, *args: Any) -> None:
        for s in strategies:
            fn = getattr(s, method, None)
            if callable(fn):
                try:
                    fn(*args)
                except Exception:  # noqa: BLE001 — one bad child must not break the rest
                    logger.exception("weather side-channel %s failed", method)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_forecast_feeder.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Lint + commit**

```bash
uv run ruff check src/sibyl/domains/weather/forecast_feeder.py tests/unit/domains/weather/test_forecast_feeder.py
git add src/sibyl/domains/weather/forecast_feeder.py tests/unit/domains/weather/test_forecast_feeder.py
git commit -m "feat(weather): add WeatherForecastFeeder (drives refresh + per-cycle side-channels)"
```

---

## Task 3: WeatherStrategyWrapper

**Files:** Create `src/sibyl/domains/weather/strategy_wrapper.py`; Test `tests/unit/domains/weather/test_strategy_wrapper.py`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/domains/weather/test_strategy_wrapper.py`:
```python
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
    assert "KXHIGHNY-26JUN10-T79" in child.md_calls   # delegated

    # next cycle: feeder.feed runs with the observed city (normalized NY->NYC)
    await w.on_cycle_start(positions=None)
    assert child.cycle_started
    assert len(feeder.calls) == 1
    strategies, cities, contracts = feeder.calls[0]
    assert "NYC" in cities                              # normalized
    assert child.strategies[0] in strategies           # ensemble children unwrapped
    assert ("NYC", "2026-06-10", "high") in contracts


@pytest.mark.asyncio
async def test_cold_start_no_observed_contracts_still_safe():
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    child, feeder, reg = _Child(), _Feeder(), _Registry()
    w = WeatherStrategyWrapper(child, feeder, reg)
    await w.on_cycle_start(positions=None)             # no observed contracts yet
    assert feeder.calls and child.cycle_started        # does not crash
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_strategy_wrapper.py -q`
Expected: FAIL — module not found.

- [ ] **Step 3: Implement `strategy_wrapper.py`**

Create `src/sibyl/domains/weather/strategy_wrapper.py`:
```python
"""Wraps a weather strategy so the WeatherForecastFeeder runs each cycle.

The same wrapper serves both books: the directional strategy (which only reads
plugin context -> needs the refresh) and the ensemble (whose 5 children also
need side-channels). Children are discovered by unwrapping `.strategies` when
present (a SignalEnsembleStrategy), else `[child]`. The refresh city/date set
is accumulated from observed on_market_data contracts (cold start: empty ->
feeder no-ops the refresh safely).
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


class WeatherStrategyWrapper(TradingStrategy):
    def __init__(self, child: TradingStrategy, feeder: Any, registry: Any) -> None:
        super().__init__()
        self._child = child
        self._feeder = feeder
        self._registry = registry
        self._observed: dict[str, tuple[str, str, str]] = {}  # cid -> (city,date,type)

    @property
    def name(self) -> str:
        return f"weather_fed:{getattr(self._child, 'name', 'child')}"

    def _children(self) -> list[Any]:
        subs = getattr(self._child, "strategies", None)
        return list(subs) if subs else [self._child]

    def _observe(self, contract_id: str) -> None:
        if contract_id in self._observed:
            return
        plugin = self._registry.get_plugin_by_name("weather") if self._registry else None
        parser = plugin.get_parser() if plugin else None
        meta = parser.parse(contract_id) if parser else None
        if meta is None:
            return
        city = normalize_city(meta.extra.get("city"))
        date = meta.extra.get("target_date")
        if city and date:
            self._observed[contract_id] = (city, date, getattr(meta, "contract_type", "") or "")

    async def on_cycle_start(self, positions: list[Any] | None = None) -> None:
        contracts = list(self._observed.values())
        cities = {c for (c, _d, _t) in contracts}
        try:
            await self._feeder.feed(self._children(), cities, contracts)
        except Exception:  # noqa: BLE001 — feeder must never wedge the cycle
            logger.exception("weather feeder.feed failed")
        await self._child.on_cycle_start(positions)

    async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
        self._observe(contract_id)
        return await self._child.on_market_data(contract_id, market_data, orderbook, positions)

    async def generate_cycle_signals(self, positions=None, equity_cents=None):
        return await self._child.generate_cycle_signals(positions, equity_cents)

    def update_bankroll(self, equity_cents: int) -> None:
        self._child.update_bankroll(equity_cents)

    async def on_fill(self, contract_id, side, price_cents, quantity) -> None:
        await self._child.on_fill(contract_id, side, price_cents, quantity)

    async def on_start(self) -> None:
        await super().on_start()
        await self._child.on_start()

    async def on_stop(self) -> None:
        await super().on_stop()
        await self._child.on_stop()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather/test_strategy_wrapper.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Lint + commit**

```bash
uv run ruff check src/sibyl/domains/weather/strategy_wrapper.py tests/unit/domains/weather/test_strategy_wrapper.py
git add src/sibyl/domains/weather/strategy_wrapper.py tests/unit/domains/weather/test_strategy_wrapper.py
git commit -m "feat(weather): add WeatherStrategyWrapper (drives feeder each cycle, serves both books)"
```

---

## Task 4: Plugin accessor + config flag + factory wiring

**Files:** Modify `src/sibyl/domains/weather/plugin.py`, `src/sibyl/config/schema.py`, `src/sibyl/cli/factory.py`; Test `tests/unit/cli/test_weather_strategy_wiring.py`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/cli/test_weather_strategy_wiring.py`:
```python
"""Factory: weather strategies resolve; weather domain wraps when flag on."""

from __future__ import annotations


def test_create_strategy_builds_each_weather_strategy():
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig

    cfg = SibylConfig()
    for name in ("cycle_sniper", "hrrr_override", "tail_harvester",
                 "pair_trader", "precip_timing"):
        strat = create_strategy(name, cfg)
        assert strat is not None


def test_weather_ensemble_is_signal_ensemble_of_five():
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig
    from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

    strat = create_strategy("weather_ensemble", SibylConfig())
    assert isinstance(strat, SignalEnsembleStrategy)
    assert len(strat.strategies) == 5
```
(If `SibylConfig()` needs required fields, mirror an existing factory test's config construction — `grep -rl "create_strategy(" tests/unit` for the pattern.)

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/cli/test_weather_strategy_wiring.py -q`
Expected: FAIL — `ValueError: Unknown strategy: 'cycle_sniper'`.

- [ ] **Step 3: Add the public forecast-service accessor to the plugin**

In `src/sibyl/domains/weather/plugin.py`, add a method to `WeatherDomainPlugin` (near `get_parser`, ~line 55):
```python
    def get_forecast_service(self):
        """The WeatherForecastService (or None) — used by the feeder."""
        return self._forecast_service
```

- [ ] **Step 4: Add the `use_forecast_feeder` flag to the schema**

In `src/sibyl/config/schema.py`, add to the weather strategy config (or the trader/strategy section that the weather book reads — match where `[strategy.futures]` etc. live). Add a boolean field:
```python
    use_forecast_feeder: bool = True  # wrap weather strategies in WeatherStrategyWrapper
```
Place it on the config object that `create_live_trader` can read for `domain == "weather"` (e.g. a `[strategy.weather]` sub-config; create the sub-config if none exists, mirroring `EnsembleStrategyConfig`). Confirm `sibyl config validate` still passes.

- [ ] **Step 5: Add the 5 + ensemble branches to `create_strategy`**

In `src/sibyl/cli/factory.py`, just before the unknown-strategy `raise ValueError` (~line 1049), add:
```python
    if name in ("cycle_sniper", "hrrr_override", "tail_harvester",
                "pair_trader", "precip_timing", "weather_ensemble"):
        from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy
        from sibyl.domains.weather.hrrr_override import HRROverrideConfig, HRROverrideStrategy
        from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader
        from sibyl.domains.weather.precip_timing import PrecipTimingConfig, PrecipTimingScanner
        from sibyl.domains.weather.tail_harvester import EnsembleTailHarvester, TailHarvesterConfig

        def _cycle_sniper():
            return CycleSniperStrategy(config=CycleSniperConfig(), registry=registry)
        def _hrrr():
            return HRROverrideStrategy(config=HRROverrideConfig(), registry=registry)
        def _tail():
            return EnsembleTailHarvester(config=TailHarvesterConfig(), registry=registry)
        def _pair():
            return CrossCityPairTrader(config=CrossCityPairConfig(), registry=registry)
        def _precip():
            return PrecipTimingScanner(config=PrecipTimingConfig(), registry=registry)

        builders = {
            "cycle_sniper": _cycle_sniper, "hrrr_override": _hrrr,
            "tail_harvester": _tail, "pair_trader": _pair, "precip_timing": _precip,
        }
        if name == "weather_ensemble":
            from sibyl.trading.signal_ensemble import SignalEnsembleStrategy
            return SignalEnsembleStrategy([b() for b in builders.values()])
        return builders[name]()
```
Update the unknown-strategy error string (line ~1050) to include the new names.

- [ ] **Step 6: Wrap weather strategies in `create_live_trader`**

In `src/sibyl/cli/factory.py`, right after `strat = create_strategy(strategy, config, registry=registry)` (~line 2187), add:
```python
    if domain == "weather" and getattr(
        getattr(config.strategy, "weather", None), "use_forecast_feeder", True
    ):
        plugin = registry.get_plugin_by_name("weather")
        fsvc = plugin.get_forecast_service() if plugin else None
        if fsvc is not None:
            from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder
            from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper
            fetcher = getattr(fsvc, "_fetcher", None)
            strat = WeatherStrategyWrapper(
                strat, WeatherForecastFeeder(fsvc, fetcher=fetcher), registry
            )
```
(Match the real attribute path for the weather flag discovered in Step 4; the `getattr` chain is defensive so non-weather/old configs are unaffected.)

- [ ] **Step 7: Run tests to verify they pass**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/cli/test_weather_strategy_wiring.py -q`
Expected: PASS (2 passed). Also run the existing weather + factory tests: `uv run pytest tests/unit/domains/weather tests/unit/cli -q` → green.

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/domains/weather/plugin.py src/sibyl/config/schema.py src/sibyl/cli/factory.py tests/unit/cli/test_weather_strategy_wiring.py
git commit -m "feat(weather): wire 5 strategies + weather_ensemble in factory; flag-gated feeder wrap for both books"
```

---

## Task 5: Config + service + dashboard

**Files:** Create `configs/paper_weather_ensemble.toml`, `deploy/systemd-user/sibyl-paper-weather-ensemble.service`; Modify `src/sibyl/monitoring/ops_dashboard.py`; Test (append to `tests/unit/cli/test_weather_strategy_wiring.py`)

- [ ] **Step 1: Write the failing test (config + dashboard)**

Append to `tests/unit/cli/test_weather_strategy_wiring.py`:
```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/cli/test_weather_strategy_wiring.py -k "ensemble_config or dashboard_registers_weather" -q`
Expected: FAIL (config file missing / registry entry absent).

- [ ] **Step 3: Create the ensemble config**

Create `configs/paper_weather_ensemble.toml` (mirror the directional weather config `configs/paper_weather_v2.toml`; read it first for the exact `[risk]`/`[trader]` shape, then set):
```toml
# Sibyl — Weather Ensemble Paper Book. Runs the 5 directional weather
# strategies via SignalEnsemble, fed live forecasts by WeatherForecastFeeder.
paper_mode = true

[strategy.weather]
use_forecast_feeder = true

[trader]
mode = "paper"
domain = "weather"
checkpoint_path = "data/paper_weather_ensemble_state.json"
# ... mirror bankroll / poll_interval / paper_spread_cents from paper_weather_v2.toml
```
Set `strategy = "weather_ensemble"` wherever the directional config sets its strategy (verify the field name in `paper_weather_v2.toml`). Fill `[risk]` + remaining `[trader]` fields to match the directional weather book.

- [ ] **Step 4: Register the dashboard book**

In `src/sibyl/monitoring/ops_dashboard.py`, in `_PAPER_STATE_REGISTRY` (near the existing weather entry), add:
```python
    "paper_weather_ensemble_state.json": ("weather", "Weather (Ensemble)"),
```

- [ ] **Step 5: Create the service**

Create `deploy/systemd-user/sibyl-paper-weather-ensemble.service` (mirror `deploy/systemd-user/sibyl-paper-weather.service` — read it for exact form):
```ini
[Unit]
Description=Sibyl weather ensemble paper book (5 strategies + forecast feeder)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory=/home/sibyl/sibyl
EnvironmentFile=/etc/sibyl/env
ExecStartPre=/bin/sh -c '[ "$$PWD" = /home/sibyl/sibyl ] || { echo "ZOMBIE GUARD"; exit 1; }'
ExecStart=/home/sibyl/sibyl/.venv/bin/sibyl run --paper --config /etc/sibyl/paper_weather_ensemble.toml --domain weather --yes
Restart=always
RestartSec=30
SyslogIdentifier=sibyl-paper-weather-ensemble

[Install]
WantedBy=default.target
```
(Match the exact guard/flags the sibling `sibyl-paper-weather.service` uses, so the `sibyl-paper-*` pwd-guard test passes.)

- [ ] **Step 6: Run tests to verify they pass**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/cli/test_weather_strategy_wiring.py tests/unit/deploy/test_paper_pwd_guard.py -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add configs/paper_weather_ensemble.toml deploy/systemd-user/sibyl-paper-weather-ensemble.service src/sibyl/monitoring/ops_dashboard.py tests/unit/cli/test_weather_strategy_wiring.py
git commit -m "feat(weather): add ensemble paper config + user-scope service + dashboard book"
```

---

## Task 6: Full local verification + push + draft PR

- [ ] **Step 1: Run the touched suites**

Run:
```bash
unset VIRTUAL_ENV && uv run pytest tests/unit/domains/weather tests/unit/cli/test_weather_strategy_wiring.py tests/unit/deploy/test_paper_pwd_guard.py -q
```
Expected: all PASS (incl. the 5 strategies' pre-existing tests, untouched).

- [ ] **Step 2: CI mirror**

Run: `unset VIRTUAL_ENV && just pre-push`
Expected: green. Fix any ruff/mypy issues (the wrapper/feeder are typed loosely with `Any` to avoid over-coupling — ensure mypy passes; tighten only if it complains).

- [ ] **Step 3: Push + draft PR**

```bash
git push -u origin claude/ws-c-weather-strategies-2026-06-04
gh pr create --draft --title "Workstream C: wire 5 dormant weather strategies + forecast feeder" --body "$(cat <<'EOF'
Implements docs/superpowers/specs/2026-06-04-workstream-c-weather-strategies-design.md. Third of four workstreams (A=#762, B=#776).

## Summary
- Fixes the foundational bug that WeatherForecastService.refresh() is never called in production (so the plugin context — and every weather strategy + the existing directional book — runs blind on static config).
- New WeatherForecastFeeder (refresh + inter-run shift deltas + duck-typed side-channels record_forecast/update_shifts/set_hourly_precip via the existing fetch_hourly_precip) + WeatherStrategyWrapper (drives the feeder each cycle, serves both books).
- Factory: 5 weather strategy branches + weather_ensemble (SignalEnsemble of the 5); create_live_trader wraps any weather strategy when use_forecast_feeder (default true).
- New ensemble paper book (config + user-scope service + dashboard entry). Kalshi->CITY_COORDS city normalization.

## Notable
- Comprehensive scope: all 5 directional strategies. WeatherMM (MM bridge) + ThresholdArbScanner (adapter) excluded; the feeder's duck-typed dispatch leaves room for them.
- The directional book's blindness is fixed too — wrapped automatically on deploy (use_forecast_feeder default true; documented per-config opt-out). Its paper P&L will change (it stops trading blind on static config — a fix, not a regression).

## Test Plan
- [x] feeder/wrapper/city-codes/factory/config/dashboard unit tests (all mocked, no network)
- [x] just pre-push green
- [ ] CI green on PR
- [ ] gmk smoke (paper): ensemble service ticks, refresh() fires, strategies emit; the directional book (auto-wrapped, default true) now reads live forecasts
EOF
)"
gh pr checks --watch
```

---

## Task 7: Deploy to gmk (paper, user-scope) — run only with explicit operator go-ahead

> User-scope (no sudo). Do NOT run until Task 6 is green AND the operator confirms.

- [ ] **Step 1: Sync + materialize config**

```bash
ssh gmk 'cd /home/sibyl/sibyl && git fetch origin && git checkout main && git pull && cp configs/paper_weather_ensemble.toml /etc/sibyl/paper_weather_ensemble.toml'
ssh gmk 'cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH && bash scripts/sync_user_units.sh && systemctl --user daemon-reload && systemctl --user enable --now sibyl-paper-weather-ensemble.service'
```

- [ ] **Step 2: Smoke — refresh fires + strategies emit**

```bash
ssh gmk 'journalctl --user -u sibyl-paper-weather-ensemble.service -n 80 --no-pager'
```
Expected: per-cycle forecast refresh (Open-Meteo fetches in the log), no crashes, and ensemble activity. Report how many of the 5 strategies emit signals and whether any city fails to normalize (logged + skipped).

- [ ] **Step 3: confirm the directional book now reads live forecasts (auto-wrapped, default true)**

On deploy the directional book (`sibyl-paper-weather.service`) is wrapped automatically (flag default true), so after `git pull` + restart it should call `refresh()` each cycle. Confirm: `journalctl --user -u sibyl-paper-weather.service -n 40 --no-pager` shows forecast fetches (no longer static config). To preserve the old static behavior instead, add `[strategy.weather] use_forecast_feeder = false` to `/etc/sibyl/paper_weather.toml` and restart.

- [ ] **Step 4: Dashboard** — confirm `Weather (Ensemble)` book appears at `https://sibyl.oldham.io`.

---

## Self-Review

**Spec coverage:** C1 feeder (Task 2) ✓; C2 wrapper (Task 3) ✓; C3 factory branches + create_live_trader wrap (Task 4) ✓; C4 flag + ensemble config + directional flip (Task 4 Step 4 + Task 5 + Task 7 Step 3) ✓; C5 service + dashboard (Task 5) ✓; C6 tests (Tasks 1-5) ✓; city normalization (Task 1) ✓. Discovered/behavior-change (directional flip) handled via the flag + Task 7 Step 3.

**Placeholder scan:** The two runtime-coupled items are explicit derive-and-verify steps, not placeholders: the `_COMPACT_TO_COORDS` map (Task 1 Step 1 discovery + `test_every_known_compact_code_resolves`) and the schema flag's exact location (Task 4 Step 4, matched to where `[strategy.*]` sub-configs live). Mirror-from-sibling steps (config/service) cite the exact sibling file to read.

**Type/name consistency:** `normalize_city` used in city_codes (Task 1), wrapper (Task 3); `WeatherForecastFeeder.feed(strategies, cities, contracts)` signature identical in the feeder (Task 2), its test, and the wrapper's call (Task 3). `use_forecast_feeder` consistent across schema (Task 4 Step 4), the create_live_trader guard (Task 4 Step 6), and the config (Task 5 Step 3). `paper_weather_ensemble_state.json` identical across config checkpoint, dashboard registry, and the dashboard test. `weather_ensemble` strategy name identical across factory branch, test, and config.
