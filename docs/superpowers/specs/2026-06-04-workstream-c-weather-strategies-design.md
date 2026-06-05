# Workstream C — Wire the Dormant Weather Strategies (Comprehensive) + Forecast Feeder

**Date:** 2026-06-04
**Status:** Design approved — pending spec review
**Branch:** `claude/ws-c-weather-strategies-2026-06-04`
**Scope:** Third of four workstreams (A=#762, B=#776; **C=this**; D=unified hedging).

## Context

The audit found 5 fully-built, unit-tested weather `TradingStrategy` subclasses with zero production callers (`EnsembleTailHarvester`, `HRRROverrideStrategy`, `CycleSniperStrategy`, `CrossCityPairTrader`, `PrecipTimingScanner`). Deeper investigation revealed **why** they're dormant — and a foundational bug:

- **`WeatherForecastService.refresh()` is never called anywhere in production** (`forecast_service.py:71`, sig `refresh(self, cities: list[str] | None = None) -> int`). The service is constructed (`factory.py:451`) and handed to the plugin, but nothing populates it — so `WeatherDomainPlugin.get_prediction_context()` (`plugin.py:58-113`) always returns the **static TOML fallback**, not live forecasts. So none of the 5 work (they read an empty context), AND **the existing directional weather book also trades blind** on static config.
- The 3 side-channel strategies need per-cycle injection that has no caller: `CycleSniperStrategy.record_forecast(city, high_f)`, `CrossCityPairTrader.update_shifts(shifts: dict[str,float], target_date)`, `PrecipTimingScanner.set_hourly_precip(city, target_date, hourly: list[float])`.
- **No forecast history** — `refresh()` overwrites `_forecasts` in place, so inter-run shift deltas must be computed by snapshotting before refresh.
- **`fetch_hourly_precip(city, target_date) -> list[float]` already exists** (`openmeteo_fetcher.py:239`) — precip_timing needs wiring, not new fetching.
- **City-code mismatch:** compact Kalshi IDs parse to `"NY"`/`"CH"` (`parser.py`) but `CITY_COORDS` uses `"NYC"`/`"CHI"` (`openmeteo_fetcher.py:34`). Needs normalization.
- `LiveTrader._poll_cycle` awaits `strategy.on_cycle_start(positions=...)` once per cycle (`live_trader.py:916`) **before** the per-contract `on_market_data` loop (`live_trader.py:957`/`1311`). `on_cycle_start` does NOT receive the contract list.
- `create_strategy(name, config, registry)` (`factory.py:601`) gets no `domain`/contracts; `create_live_trader` (`factory.py:2100`) DOES know `domain` and holds `config` — it calls `create_strategy` at `factory.py:2187`. Weather contracts are dynamically auto-generated (`_auto_generate_contracts` returns a refresher, `factory.py:2551`).

Operator decisions (2026-06-04): **comprehensive** — all 5 directional strategies (exclude `WeatherMM` MM-bridge + `ThresholdArbScanner` adapter); **also fix the directional book**'s refresh blindness; **derive refresh cities from the contract set**; **gate the directional behavior-change behind a config flag**.

## Components

### C1 — `WeatherForecastFeeder` (new, the missing per-cycle driver)
`src/sibyl/domains/weather/forecast_feeder.py`. Reusable; owns prior-forecast snapshot state + a compact→`CITY_COORDS` normalization map. API:
- `__init__(forecast_service, *, fetcher=None)`.
- `async def feed(self, strategies: list, cities: set[str], contracts: list[ContractMetadata]) -> None`:
  1. snapshot `{city: get_forecast(city, date).forecast_high_f}` for the current cache (for delta computation);
  2. `await forecast_service.refresh(sorted(cities))` (**the call nobody makes**) — populates GFS/ensemble/ECMWF/HRRR for those cities;
  3. compute per-city inter-run temp deltas (`current − snapshot`) → `update_shifts(deltas, target_date)` on any child that supports it;
  4. `record_forecast(city, current_high)` on any child that supports it;
  5. for `precipitation`-type contracts, `set_hourly_precip(city, date, await fetcher.fetch_hourly_precip(city, date))` on any child that supports it.
- Side-channels dispatched by duck-typing (`hasattr`), so the feeder is strategy-agnostic (directional children simply receive none).
- City normalization: a small `_COMPACT_TO_COORDS` map (`NY→NYC`, `CH→CHI`, …) + passthrough for already-canonical codes; `None`-guarded so unknown cities are skipped, not crashed.

### C2 — `WeatherStrategyWrapper(TradingStrategy)` (new, serves BOTH books)
`src/sibyl/domains/weather/strategy_wrapper.py`. Holds `{child: TradingStrategy, feeder: WeatherForecastFeeder, registry}`.
- Accumulates the city/date universe by **observing `on_market_data(contract_id, …)`** — parses each contract → normalized city + target_date into `_observed` (this cycle's set rolls into next cycle's refresh set; cold-start uses `config.trader.contract_ids` cities, else all 15 `CITY_COORDS`).
- `async on_cycle_start(positions)`: `await feeder.feed([child or child's children], cities=self._refresh_set, contracts=self._observed_contracts)` BEFORE delegating; then `await child.on_cycle_start(positions)`.
- `on_market_data`/`on_fill`/`on_settlement`/`generate_cycle_signals`/`update_bankroll`: record the contract (in `on_market_data`) then delegate to `child`.
- For the ensemble, `child` is a `SignalEnsembleStrategy` whose 5 children are the weather strategies (the feeder pushes side-channels to those grandchildren — the wrapper unwraps `child.strategies` when present, else `[child]`).

### C3 — Factory wiring
- `create_strategy` (`factory.py`): add 5 branches building the individual strategies with `registry=` (CycleSniper/HRROverride/EnsembleTailHarvester/CrossCityPairTrader/PrecipTimingScanner), plus `weather_ensemble` → `SignalEnsembleStrategy([the 5])`. Update the unknown-strategy error string.
- `create_live_trader` (`factory.py:~2187`): when `domain == "weather"` AND the feeder flag is on, wrap the built strategy: `strat = WeatherStrategyWrapper(strat, feeder, registry)`, where `feeder` is built from the weather plugin's `forecast_service` (via `registry`). This is the single seam that gives BOTH the directional book and the ensemble book live forecasts.

### C4 — Config
- New `[strategy.weather]` (or reuse existing) flag `use_forecast_feeder: bool` (schema + loader), **default true**. The wrap in C3 is gated on it.
- New `configs/paper_weather_ensemble.toml`: `domain=weather`, `strategy=weather_ensemble`, `use_forecast_feeder=true`, paper, its own checkpoint `data/paper_weather_ensemble_state.json`, sensible bankroll (mirror the directional weather config).
- The existing directional book (`/etc/sibyl/paper_weather.toml` on gmk; checked-in `configs/paper_weather_v2.toml`) is wrapped **automatically on deploy** (flag default true) — ending its blindness with no per-config change. An explicit `[strategy.weather] use_forecast_feeder = false` opts out (documented in the affected configs).

### C5 — Service
New `deploy/systemd-user/sibyl-paper-weather-ensemble.service` (user-scope, like every `sibyl-paper-*`), `sibyl run --paper --config /etc/sibyl/paper_weather_ensemble.toml --domain weather --yes`. Dashboard registry entry for `paper_weather_ensemble_state.json` → `("weather", "Weather (Ensemble)")` in `ops_dashboard.py`.

### C6 — Tests
- Feeder: city normalization (compact + canonical + unknown); snapshot→delta math; side-channel duck-dispatch (a fake child with/without each method); precip-only hourly fetch (mock fetcher). No live network (mock the service/fetcher).
- Wrapper: `on_cycle_start` calls `feed` before delegating; `on_market_data` accumulates observed cities then delegates; ensemble-unwrap (`child.strategies`).
- Factory: `create_strategy("weather_ensemble")` builds a `SignalEnsembleStrategy` of the 5; `create_live_trader(domain="weather", flag on)` returns a `WeatherStrategyWrapper`; flag off → unwrapped.
- Config/wiring: new TOML loads, flag present; service references the config; dashboard registry entry.

## Out of scope / Discovered
- **`WeatherMM`** (a `MarketMaker` factory + `WeatherFairValueBridge` needing per-cycle `refresh_fair_value`) and **`ThresholdArbScanner`** (a scanner, not a `TradingStrategy` — needs an adapter). Excluded per operator decision; the feeder's duck-typed side-channel dispatch leaves room to add them later.
- **Behavior change (intended):** wrapping the directional book ends its static-config blindness — its paper P&L/behavior shifts once this deploys (flag default true). This is a fix, not a regression (it was trading blind on static config before). The opt-out (`use_forecast_feeder=false`) is documented in the affected configs for anyone who must preserve the old behavior.
- `refresh()`'s internal date horizon (which target_dates it populates per city) is taken as-is; if a contract's date falls outside the refreshed horizon the feeder simply finds no forecast (fail-safe: no side-channel pushed, strategy returns []). Verified on the gmk smoke.

## Verification plan
- **Unit:** the C6 suite (all mocked, no network). `ruff`/`mypy` clean. The 5 strategies' existing unit tests still pass (we don't modify them).
- `sibyl config validate` accepts the new flag + config.
- `just pre-push` green.
- **gmk smoke (paper, user-scope, gated on go-ahead):** deploy the ensemble service; confirm `on_cycle_start` triggers a `refresh()` (journal shows forecast fetches), the 5 strategies receive their side-channels, and at least some emit signals into the ensemble (watch for `[ensemble]` activity). The directional book is auto-wrapped on deploy (flag default true) — confirm it now reads live forecasts (context no longer static). Confirm both books appear on the dashboard.

## Rollback
Per-book: `use_forecast_feeder=false` (instant revert to prior behavior — directional book returns to its old static-config state) + `systemctl --user disable --now sibyl-paper-weather-ensemble.service` + delete the new files + revert the dashboard line. The 5 strategy classes and the feeder are additive; nothing existing is deleted.

## Open questions
None blocking. The exact `refresh()` date horizon + the precise factory wrap line are confirmed during implementation (the seam is `create_live_trader` post-`create_strategy`, gated on the flag). The directional book is wrapped by default on deploy (flag default true), fixing its blindness; a per-config `use_forecast_feeder=false` opts out if a static-config soak must be preserved.
