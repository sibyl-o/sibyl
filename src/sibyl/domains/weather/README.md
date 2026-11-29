# Weather Domain

Sixth domain plugin. XGBoost ensemble + bias-corrected GFS forecasts for Kalshi weather contracts (daily high, daily low, snowfall, precipitation). 42-feature extractor with GFS ensemble uncertainty, 4-season bias correction, logistic snow gate, PAVA monotonicity enforcement.

## Model Architecture

```
Contract ID ──▶ WeatherContractParser
                     │
          ┌──────────┼──────────┬──────────┐
          ▼          ▼          ▼          ▼
     KXHIGH-*    KXLOW-*   KXSNOW-*   KXRAIN-*
     daily_high  daily_low  snowfall  precipitation
          │          │          │          │
          └──────────┴──────────┴──────────┘
                     ▼
          WeatherPredictionModel
                     │
     ┌───────────────┼───────────────┐
     ▼               ▼               ▼
XGBoost          BiasCorrector   EnsembleFetcher
(42 features)   (4-season,      (31-member GFS,
                 per-city)       uncertainty)
     │               │               │
     └───────────────┼───────────────┘
                     ▼
          Temperature: bias-corrected normal CDF
          Snow/Precip: zero-inflated log-normal
                     │
                     ▼
          enforce_monotonicity(PAVA) per city/date batch
```

### Edge Source

GFS has systematic per-city, per-season biases that raw market prices do not fully account for:
- Under-predicts summer highs in desert cities (PHX, DFW)
- Over-predicts lows in cities with marine influence (SFO, SEA)
- Ensemble spread provides day-specific uncertainty (vs seasonal average)

## Contract Parser Patterns

| Pattern | Type | Example |
|---------|------|---------|
| `KXHIGH{CITY}-{YY}{MON}{DD}-{T\|B}{LABEL}` (compact — what the live scanner emits) | daily_high | `KXHIGHCHI-26SEP18-B76.5` |
| `KXLOW{CITY}-{YY}{MON}{DD}-{T\|B}{LABEL}` (compact) | daily_low | `KXLOWDEN-26MAY09-B38.5` |
| `KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}` / `KXLOW-…` (legacy) | daily_high / daily_low | `KXHIGH-26JAN15-CHI-T35` |
| `KXSNOW-{YY}{MON}{DD}-{CITY}-S{INCHES}` | snowfall | `KXSNOW-26JAN15-CHI-S6` |
| `KXRAIN-{YY}{MON}{DD}-{CITY}-R{INCHES}` | precipitation | `KXRAIN-26JAN15-CHI-R1` |
| `KXWIND-{YY}{MON}{DD}-{CITY}-W{MPH}` | wind_speed | `KXWIND-26JAN15-CHI-W25` |

**The `T`/`B` letter is a rung LABEL, not a direction (#2289).** From Kalshi's `rules_primary`, 2026-09-18: `KXHIGHCHI-26SEP18-T77` is `greater` 77, `…-T70` is `less` 70, and `…-B76.5` is the INTERVAL [76, 77]. Measured 2026-09-18 on 1,219 settled contracts carrying both the venue's determination and our observed high: the ticker-letter reading agreed with the venue's verdict about 48% of the time (`parser.py` says 47.9%, `docs/VENUE_FACTS.md` 48.0%), the venue geometry 85.3% (99.3% more than 2°F from a flip point). No checked-in query reproduces these figures. Geometry therefore comes only from `parse_from_market(market)` (`strike_type`/`floor_strike`/`cap_strike`). `parse()` is kept for city/date/type, and its direction is a heuristic. Every parse carries `extra["geometry_source"]` = `"venue"` or `"ticker_heuristic"`. `resolve_from_geometry` applies the venue's comparisons verbatim (`greater`/`less` strict, `between` inclusive) and returns None when undecidable, never False.

## Supported Cities (15)

```
NYC  CHI  LAX  DFW  DEN  MIA  PHX  SEA
ATL  BOS  MSP  DTW  STL  SFO  DCA
```

`SFO` is marked unreliable (marine layer causes large GFS errors).

## Feature Extractor (42 features)

| Category | Features | Count |
|----------|----------|-------|
| Temperature | forecast_high/low, departure_from_norm_high/low, temp_spread, apparent_temp_max/min, apparent_temp_spread | 8 |
| Wind | wind_speed_max, wind_gusts_max, wind_direction, wind_gust_ratio | 4 |
| Precipitation | precip_sum, snowfall_sum, precip_probability_max/mean, precip_prob_spread, precip_hours | 6 |
| Solar/Comfort | sunshine_duration, shortwave_radiation, daylight_hours, et0_evapotranspiration | 4 |
| Temporal | month_sin/cos, day_of_year_sin/cos, days_until_target, forecast_lead_hours | 6 |
| Geographic | latitude, longitude, is_coastal | 3 |
| Threshold | threshold_offset | 1 |
| Ensemble (6) | ensemble_temp_std, ensemble_temp_iqr, ensemble_agreement, ensemble_skew, ensemble_precip_prob_any, ensemble_spread_ratio | 6 |
| Metadata | contract_type_high, contract_type_low, contract_type_snow, contract_type_precip | 4 |

## Data Sources

| Source | API | Auth | Usage |
|--------|-----|------|-------|
| Open-Meteo GFS | `api.open-meteo.com/v1/gfs` | None (free) | Deterministic forecasts (all daily variables) |
| Open-Meteo Historical | `historical-forecast-api.open-meteo.com` | None (free) | Historical forecasts for bias training |
| Open-Meteo Ensemble | `ensemble-api.open-meteo.com/v1/ensemble` | None (free) | 31-member GFS ensemble (uncertainty) |
| NWS Observations | `api.weather.gov` | None (free) | Observed actuals (temperatures, precip, snow): the realized scalar CRPS scores against, and bias/training data. NOT the settlement source: the YES/NO comes from `venue_determination`, Kalshi's own verdict (#2313), and Kalshi settles on The Weather Company at a named station |

Forecast data is file-cached per city-date. Cache TTL configurable (default 6h). Retry logic with 3 retries via `httpx.AsyncHTTPTransport`.

## Bias Correction (4-season)

| Parameter | Description |
|-----------|-------------|
| `bias_mean` | Mean(GFS - NWS) in Fahrenheit |
| `bias_std` | Std(GFS - NWS) = forecast uncertainty |
| `n_observations` | Training sample count per city/season |
| Seasons | Winter (Dec-Feb), Spring (Mar-Apr), Summer (May-Sep), Fall (Oct-Nov) |

Correction: `corrected_temp = forecast_temp - bias_mean`, `sigma = bias_std`

Defaults: `bias_mean=0.0`, `sigma=4.0-4.5` -- conservative until trained.

Backward compat: old 2-season JSON files auto-interpolate spring/fall from winter+summer.

## Snow/Precip Model

- **Snow gate**: Logistic function `_snow_p_zero_from_temp(temp, midpoint, scale)` — smooth P(no snow) from temperature. City-specific midpoints (Denver snows warmer than Atlanta).
- **Precip model**: Zero-inflated log-normal. `p_zero` from `precip_probability_max` (1 - prob/100). When precip > 0, log-normal exceedance `P(X > threshold)`.
- **Learned sigma**: `sigma_ln` fitted from historical `(forecast, observed)` pairs via MLE. Saved as `precip_params.json`.

## Training Pipeline

- Group-aware temporal split prevents leakage from synthetic samples (all samples from same `(city, date)` in same split)
- Optional Optuna hyperparameter tuning (`tune=True`, 50 trials, Brier score objective)
- Artifacts: XGBoost model, bias corrections JSON, precip_params.json

## Confidence Model

Base: 0.4 * signal_strength + 0.3 * precision + 0.3 * observation_factor

- Signal strength: `abs(probability - 0.5) * 2`
- Precision: `1 - sigma / 10`
- Observation factor: `min(1, n_obs / 100)`
- Horizon scaling: `confidence *= max(0.3, 1.0 - 0.1 * days_ahead)`

## Monotonicity Enforcement and Cell Pricing

PAVA (Pool Adjacent Violators Algorithm) keeps the SURVIVAL ladder S(t) = P(high > t) monotone. It pools once per (event, snapshot) over the event's CUT points, read from `ladder_cache`. A temperature contract's probability is its **cell mass** in the venue's integer partition, not S(t) (#2289):
- `less 70` → P = 1 − S(69.5); `[70, 71]` → S(69.5) − S(71.5); `greater 77` → S(77.5) (`parser.cell_cut_points` / `event_cut_points`)
- The cells telescope to 1 for any monotone S. Before the fix, the per-event cell sums on the production ledger had a median of 3.459 (min 1.602, max 4.600) across the 315 settled `weather_v2` events, and none was within 0.02 of 1. Measured 2026-09-18 (see the comment in `monitoring/weather_crps.py`); no checked-in query reproduces it.
- Without the event's ladder the contract's cell cannot be placed, and `predict_full` refuses with `cell_unplaceable` rather than emitting S(t).

## Staleness Detection

GFS runs every 6 hours (00Z, 06Z, 12Z, 18Z) with ~4h processing delay:
- `latest_available_run()` — most recent GFS run available now
- `is_stale(fetched_at)` — True if a newer model run is available
- `hours_since_fetch()` — staleness metric

## Production Trading

### Paper Trading

```bash
# 1. Train bias corrections + XGBoost (fetches ~90-180 days of historical data)
uv run sibyl train weather --xgboost --n-days 180 --output models/weather_v2

# 2. Scan live Kalshi weather markets
uv run sibyl markets scan --domain weather

# 3. Run paper trader
uv run sibyl run --paper --config configs/paper_weather_v1.toml --domain weather
```

### Data Flow (Production)

```
WeatherForecastService.refresh()
    │  (async, fetches all cities × 7 days)
    │  (optional: ensemble=True for uncertainty)
    ▼
In-memory forecast cache + ensemble cache
    │
    ▼
WeatherDomainPlugin.get_prediction_context(metadata)
    │  (sync lookup by city + target_date)
    ▼
WeatherPredictionModel.predict_full(**context)
    │  (bias correction → normal CDF / log-normal → probability)
    ▼
enforce_monotonicity() per city/date batch
    ▼
Trading signal (with horizon-scaled confidence)
```

### Contract Generation (Paper Mode)

When no live Kalshi markets, paper mode generates synthetic contracts:
- 14 cities × 7 days × 3 thresholds × 2 types (high/low) = ~588 contracts
- Thresholds: forecast ± [-5, 0, +5]°F (with forecast) or seasonal fallback

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `WeatherDomainPlugin` -- forecast service integration, ensemble support, extended context fields |
| `parser.py` | `WeatherContractParser` -- 7 regex patterns (high/low in legacy + compact form, snow/precip/wind), FX- prefix for ForecastEx. `parse_from_market` takes geometry from the venue's `strike_type`/`floor_strike`/`cap_strike` (#2289); `parse()`'s direction is a ticker heuristic. Also exports `resolve_from_geometry`, `cell_cut_points` and `event_cut_points` |
| `model.py` | `WeatherPredictionModel` -- XGBoost + bias-corrected GFS, normal CDF, log-normal snow/precip, logistic snow gate, PAVA monotonicity, horizon scaling, ensemble sigma |
| `touchable.py` | Side, executable price and Kelly fraction against the price you can actually TRADE — a YES buy pays the ask, a NO buy costs `100 - bid`. Sizing off the mid overstates edge by half the spread on every entry: harmless while the spread was synthetic, wrong once the book carries a real two-sided quote. Returns nothing for a model INSIDE the spread, which the mid version scored as profitable against a price neither side can trade. |
| `baseline_observations.py` | `build_observation_signals()` -- the unselected market baseline (PR #2014): one uniform `record_only` observation per SCANNED strike (coherent PAVA ladder P(YES) from the model's own memo, the venue's real two-sided touch, `quantity=0`, one shared `snapshot_id`/`predicted_at` per event ladder), `strategy="weather_baseline"`. Driven once per moved forecast from `LiveTrader._record_weather_baseline_observations` at end of cycle; the quote comes from the shared `KalshiQuoteFeed` sweep (#2037). The decision rows and the observation rows are each self-sufficient cohorts -- never union them, and never filter to "the ones we did not trade" (that re-creates the selection in reverse). **Readers are NOT cut over yet**: `_CRPS_LEDGER_SELECT`, the completeness gate and the doctor probe stay on the decision-row cohort until n >= 100 settled observation events or 30 days of accrual, then the operator decides (second PR). Aliveness proof through the real composition root: `tests/unit/execution/test_weather_baseline_aliveness.py`. Only a book with a ledger identity source records anything -- `/etc/sibyl/paper_weather.toml` (`[tournament] model_id = "weather_v2"`) does; the ensemble book has none. |

### Quote provenance reference design (closed #2046)

Tag `ref/weather-provenance-2026-08-31` preserves the closed #2046 design: `quote_provenance` / `quote_basis` stamps on every weather signal (the touch a strategy actually priced against, `synthetic` vs `kalshi_live`) plus a shadow-domain quote gate, with `touchable.py` refusing a synthetic touch. It was not merged as a whole; the piece that landed is its freshness gate on `LiveTrader._stamp_quote_metadata` (PR #2014): the raw touch is stamped only when `PaperMarketClient.quote_quality()` reports `fresh`, a stale installed quote is marked `quote_source = "synthetic_stale"` instead of recorded, and a producer-set `quote_basis` is final. Consult the tag before re-deriving any of it.
| `feature_extractor.py` | `WeatherFeatureExtractor` -- 42 features, ensemble uncertainty, monthly normals |
| `trainer.py` | `WeatherTrainer` -- XGBoost training, group-aware split, Optuna tuning, learned precip sigma |
| `market_scanner.py` | `WeatherMarketScanner` -- Kalshi KXHIGH/KXLOW/KXSNOW/KXRAIN discovery, min_edge/min_hours_to_expiry |
| `forecastex_scanner.py` | `ForecastExWeatherScanner` -- IBKR ForecastEx weather contract discovery (FX- prefix), offline+online modes |
| `contract_generator.py` | `generate_paper_contracts()` -- synthetic contract IDs for paper mode |
| `bias_trainer.py` | `train_bias()` -- bootstrap bias corrections from historical data |
| `data/forecast_service.py` | `WeatherForecastService` -- sync-access forecast cache (async refresh), ensemble option |
| `data/openmeteo_fetcher.py` | `OpenMeteoFetcher` -- GFS forecasts via Open-Meteo, all daily vars, file-cached, retry, cache TTL |
| `data/ensemble_fetcher.py` | `EnsembleFetcher` -- 31-member GFS ensemble via Open-Meteo Ensemble API, statistics (mean/std/percentiles/skew) |
| `station_tz.py` | `CITY_TIMEZONES` + `city_timezone(city)` -- the per-station IANA zone that defines the settlement day. Kalshi settles on the observing station's LOCAL calendar day, so both `data/nws_fetcher.py::_local_day_features` (observations) and `data/openmeteo_fetcher.py::request_timezone` (forecasts, and the five sibling model fetchers) resolve through this one map -- previously observations used a 48h UTC window and forecasts hardcoded `America/New_York`, so the two sides were bucketed on different days for 9 of 15 cities. `test_every_station_has_a_timezone` locks `CITY_STATIONS` as a subset. |
| `venue_stations.py` | `VENUE_STATIONS` -- weather v4 R1: one row per daily-HIGH series the venue lists (24; SAN/TTN/EWR/SDF flagged `deferred`), keyed by SERIES, not city. Each row is parsed from the venue's own `rules_primary` ("recorded at <city> (CLIxxx) … according to <source>") plus the NWS record of that station, captured in `venue_rules_snapshot.json` (public GETs, 2026-09-30). It disagrees with the city chain on purpose: Chicago settles at Midway (`CLIMDW`), not O'Hare. **Zero live consumers until v3's look-1**: `test_venue_stations_freeze.py` scans `src/sibyl`, `scripts/` and `tools/` with `importers_of_table` and allows only this module and `doctor/probes/venue_rules.py` (R4, the daily drift check that pages CRITICAL through `scripts/doctor_probe_alert.py`). The scanner reads LITERAL module names (imports, `import_module` absolute, relative or aliased, `__import__` with `fromlist`): a tripwire against an accidental consumer, not a security boundary. `rules_template` masks a rule's day and strike so R4 can compare the rest of its wording; `strike_agrees` checks the masked strike phrase against the leg's own `strike_type`/`floor_strike`/`cap_strike` (on the real TRAIN archive: one template per series over 10,560 legs, 0 disagreements). R4 watches every daily series in the venue's "Climate and Weather" category whose ticker contains `HIGH` (the KXHIGH* prefix, the legacy HIGH* shells, KXDENHIGH-style names); its blind spot is a daily-maximum series filed under another category or named without `HIGH`. |
| `data/nws_fetcher.py` | `NWSFetcher` -- NWS observations (the realized scalar; the outcome is the venue's verdict, #2313), C-to-F conversion, precipitation/snowfall parsing |
| `data/bias_correction.py` | `BiasCorrector` -- per-city/4-season bias model, JSON save/load, backward compat for 2-season files |
| `data/staleness.py` | `is_stale()`, `latest_available_run()`, `hours_since_fetch()` -- GFS run cycle awareness |
| `bayesian_expert.py` | `WeatherBayesianExpert` -- conjugate normal-normal updating, per-city/variable posterior tracking |
| `serving.py` | `SERVED_TIERS` (`frozenset({"paper_active"})` since RSI S3) + `NOT_SERVED_CONSEQUENCE` -- the registry tiers the weather book serves, per tier. It serves its pinned `model_dir` (weather_v2) and the registry's paper_active θ (`theta_serving.py`), never the production row, so `autopilot.retrain_loop._weather_serving_interlock(domain, tier)` HOLDS every AUTOPILOT weather write into production and lets the canary's Edge A into paper_active (under the family's registration lock, `registry.transition(lock_keys=)`); the two `sibyl model` promote commands (`promote`, `promote-from-shadow --promote-registry`) warn on a production promote. Six other promote paths do neither yet (`research promote --force`, the chat-ops consumer, `supervisor approve`/`rollback`, `model auto-promote weather`, and the unscheduled, dry-run-by-default `supervisor retrain`): #2382. Only exactly a frozenset of tier names counts; a fault reading it holds too. |
| `theta_serving.py` | `ThetaServer` + `resolve_served_theta` -- RSI S3 production serving. A book with `[domains.weather] serve_registry_theta = true` (paper only; the factory refuses a live book or a strategy that cannot apply it) re-reads the registry every cycle: a paper_active θ of the committed weather_logit_blend family, resolved by `metrics.config_hash` (`weather_predictor.committed_predictor`, shared with the live gate) with weather_v2 in production, is served as `predict_event` on one snapshot per event (the incumbent's P(YES) from directional, the recorder's touch, the scorer's rest cell via `weather_fitness.has_rest_cell`/`rest_cell_mass`). Quoted legs only (an unquoted leg gets no entry), entries only before the 10:00 local forecast cutoff, and HOLD (no new entries, exits on the incumbent) on an unreadable registry, a digest mismatch, a parent rollover, a non-family paper_active row, or a θ the book served that left paper_active. θ never writes `_cell_memo`, so the weather_baseline cohort keeps recording the incumbent. No paper_active row: the incumbent, unchanged. A served signal carries `weather.logit_blend_theta_cell` and a `theta_served` stamp, and its ledger row is θ's model_id. Writes the S3c capability file (`data/serving/paper_weather.json`) the single-look canary's readiness reads. |
| `bayesian/` | R scripts (`train_weather.R`, `export_posterior.R`) |
