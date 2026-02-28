# Weather Trading Strategies Design

**Date**: 2026-02-28
**Status**: Approved
**Scope**: 6 new weather-specific trading strategies

## Context

Weather domain has solid prediction infrastructure (58-feature XGBoost + bias-corrected GFS, 4 contract types, 15 cities, 4 NWP sources) but only 3 trading strategies:
- **Directional** (generic, no weather tuning)
- **Weather Straddle** (NWP disagreement >5F)
- **Threshold Arb** (monotonicity violations)

Weather markets have unique properties: deterministic resolution, multiple correlated thresholds per city/date, 6-hour data refresh cycles, and regional spatial correlation. These create exploitable edges that general strategies miss.

## Strategy 1: GFS Cycle Sniper

**Edge**: Data freshness. GFS runs every 6h; market prices embed prior run.

**File**: `src/sibyl/domains/weather/cycle_sniper.py`

`CycleSniperStrategy(TradingStrategy)` wraps `staleness.forecast_cycle_advantage()`. Tracks previous forecast per city, detects inter-run temperature shifts, adds 0-3c edge bonus when cycles_ahead >= 1 and |temp_shift| >= 2F.

**Config**: `min_temp_shift_f=2.0`, `max_bonus_cents=3`, `min_cycles_ahead=1.0`, `kelly_fraction_cap=0.15`

**Tests**: ~8

## Strategy 2: HRRR Short-Range Override

**Edge**: Resolution. HRRR 3km vs GFS 25km for 0-1 day leads.

**File**: `src/sibyl/domains/weather/hrrr_override.py`

`HRRROverrideStrategy(TradingStrategy)` fires only for lead_days <= 1. When |hrrr_high - gfs_high| >= trigger_f, recomputes probability with 80% HRRR weight. Superior for convective events (thunderstorms, wind gusts).

**Config**: `trigger_disagreement_f=3.0`, `hrrr_weight=0.8`, `max_lead_days=1`, `kelly_fraction_cap=0.12`, `min_edge_cents=4`

**Tests**: ~10

## Strategy 3: Cross-City Pair Trader

**Edge**: Spatial lag. Weather systems move regionally; adjacent cities reprice with 6-12h delay.

**File**: `src/sibyl/domains/weather/pair_trader.py`

`CrossCityPairTrader(TradingStrategy)` wraps `SpatialEdgeScanner`. When source city shifts >=4F and adjacent target city hasn't moved, trades target city contracts directionally. Cooldown per city-pair, max 3 open pairs.

**Config**: `min_lag_f=3.0`, `min_shift_f=4.0`, `cents_per_degree=2`, `max_open_pairs=3`, `cooldown_seconds=900`, `kelly_fraction_cap=0.08`

**Tests**: ~12

## Strategy 4: Ensemble Tail Harvester

**Edge**: Fat tails. 31-member GFS ensemble reveals fat tails that markets price thin-tailed.

**File**: `src/sibyl/domains/weather/tail_harvester.py`

`EnsembleTailHarvester(TradingStrategy)` uses ensemble quantiles. When p90-p10 spread > 12F, identifies "tail contracts" at thresholds beyond p75/below p25. Buys cheap contracts (<25c) where ensemble supports >15% probability. Skewness-aware.

**Config**: `min_spread_f=12.0`, `max_market_price_cents=25`, `min_ensemble_prob=0.15`, `kelly_fraction_cap=0.06`, `max_open_tails=6`, `use_skew=True`

**Tests**: ~10

## Strategy 5: Precipitation Timing Scanner

**Edge**: Temporal granularity. GFS hourly precip shows concentration; daily contracts can't distinguish.

**File**: `src/sibyl/domains/weather/precip_timing.py`

`PrecipTimingScanner(TradingStrategy)` analyzes hourly precip distribution. Computes 3-hour concentration ratio. When concentration > 0.8 (thunderstorm), fade expensive rain contracts. When concentration < 0.3 (steady rain), buy cheap rain contracts.

Requires new `OpenMeteoFetcher.fetch_hourly_precip()` method.

**Config**: `concentration_threshold=0.8`, `steady_threshold=0.3`, `fade_min_market_cents=55`, `buy_max_market_cents=45`, `min_daily_precip_in=0.1`, `kelly_fraction_cap=0.08`

**Tests**: ~10 strategy + ~4 fetcher

## Strategy 6: Weather Market Maker (Config Preset)

**Edge**: Spread capture. Weather contracts are less liquid; wider spreads persist.

**File**: `src/sibyl/domains/weather/weather_mm.py`

Factory `create_weather_market_maker()` configures existing `MarketMaker` with weather-optimized params. `WeatherFairValueBridge` injects model probabilities via `set_fair_value()`. Widens spread when ensemble std > 5F. Only quotes lead_days >= 2.

**Config**: `base_spread_cents=4`, `max_inventory=30`, `quote_size=10`, `uncertainty_multiplier=3.0`, `min_lead_days=2`, `refresh_interval_seconds=300`, `ensemble_std_threshold_f=5.0`

**Tests**: ~8

## Summary

| # | Strategy | Edge Source | Risk | Tests |
|---|----------|-----------|------|-------|
| 1 | Cycle Sniper | Data freshness (0-3c) | Low | ~8 |
| 2 | HRRR Override | Resolution (3km) | Low | ~10 |
| 3 | Pair Trader | Spatial lag (6-12h) | Medium | ~12 |
| 4 | Tail Harvester | Ensemble fat tails | Medium | ~10 |
| 5 | Precip Timing | Hourly distribution | Medium | ~14 |
| 6 | Weather MM | Spread capture | Low | ~8 |
| | **Total** | | | **~62** |

6 new files, 2 modified (openmeteo_fetcher.py, schema.py), 6 new test files.
