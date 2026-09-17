# Weather Domain

Sixth domain plugin. XGBoost ensemble + bias-corrected GFS forecasts for Kalshi weather contracts (daily high, daily low, snowfall, precipitation). 42-feature extractor with GFS ensemble uncertainty, 4-season bias correction, logistic snow gate, PAVA monotonicity enforcement.

## Verified venue target boundary (2026-09-16)

Compact Kalshi temperature IDs require immutable per-market rules and structured
strikes. `B75.5` can mean 75–76°F; `T71` can be a lower tail. Discovery and the
public quote feed capture each market's rules. Unknown/conflicting definitions
remain structurally parseable for positions and risk, but cannot produce new
weather forecasts or independent strategy quotes/signals.

The historical Chicago NWS daily-climate target is Midway/KMDW. Current captured
rules instead name The Weather Company (CLIMDW). Product versions stay separate;
current series rules never define historical markets. Forecast caches carry the
requested station-grid basis and old city-center caches are rejected.

**Shipped `weather_v2` cannot serve these corrected targets.** Its artifacts have
no compatible station/product training provenance. `model.py` requires
`weather_target_basis.json`, matching station, product, metric, units, geometry
version and forecast location, with SHA-256 hashes for the consumed artifact
bundle. Every declared component must also load successfully; an unusable
component cannot authorize its loader's fallback. Baseline rows require the same
admission and a matching compact forecast memo, so legacy/static forecasts cannot
be relabeled as verified observations. This change creates no production manifests or trained artifacts. The
observation-extrema trainers remain research-only; copying metadata onto their
outputs is not a valid retrain.

`trainer.py` partitions whole dates before fitting bias and precipitation spread
parameters. Early stopping and calibration use disjoint chronological dates;
reported metrics describe uncalibrated model selection, not independent holdout
skill. Both API trainers preserve the NWS/IEM observation channel and mark the
historical forecast issue time unknown. `training_contract.py` stages a complete
bundle into a fresh/empty output directory and writes supplied input rows, their
hash, split dates and component hashes to `training_receipt.json`. This research
receipt never authorizes compact targets or produces `weather_target_basis.json`.
Use a new output path for each fit; existing models, calibrators and posteriors
cannot be overwritten or inherited. An externally fitted bias has unknown fit
dates and is refused by classifier training.

Money settles from final venue YES/NO. CRPS additionally requires verified final
`expiration_value`, matching the frozen prediction target. Neither METAR extrema
nor bin midpoints stand in for that scalar. New complete partitions produce
`daily_high@kalshi_daily_integer_v1:<product>:decision` or `:baseline` series;
row kinds never mix, old CRPS is not overwritten, and baseline series cannot
become primary measurement-health or live-gate evidence. See
[implementation report](../../../../docs/audits/2026-09-16-weather-contract-semantics.md).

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

## Contract Parser Patterns (4)

| Pattern | Type | Example |
|---------|------|---------|
| `KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}` | daily_high | `KXHIGH-26JAN15-CHI-T35` |
| `KXLOW-{YY}{MON}{DD}-{CITY}-T{TEMP}` | daily_low | `KXLOW-26JAN15-NYC-T20` |
| `KXSNOW-{YY}{MON}{DD}-{CITY}-S{INCHES}` | snowfall | `KXSNOW-26JAN15-CHI-S6` |
| `KXRAIN-{YY}{MON}{DD}-{CITY}-R{INCHES}` | precipitation | `KXRAIN-26JAN15-CHI-R1` |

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
| NWS Observations | `api.weather.gov` | None (free) | Feature data and legacy synthetic observation adapter; not compact venue settlement truth. |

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

## Monotonicity Enforcement

PAVA (Pool Adjacent Violators Algorithm) ensures:
- P(T > 30°F) >= P(T > 35°F) for same city/date
- Applied at batch level after scanning all thresholds per city/date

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
| `parser.py` | `WeatherContractParser` -- high/low/snow/precip/wind patterns; unbound ForecastEx aliases refused |
| `contract_geometry.py` | Immutable `WeatherTarget`, rule verification, shared interval/tail CDF projection and frozen-target scalar validation. |
| `settlement.py` | Public current/historical market snapshots; final binary outcome plus separately validated scalar provenance. |
| `model.py` | `WeatherPredictionModel` -- XGBoost + bias-corrected GFS, normal CDF, log-normal snow/precip, logistic snow gate, PAVA monotonicity, horizon scaling, ensemble sigma |
| `touchable.py` | Side, executable price and Kelly fraction against the price you can actually TRADE — a YES buy pays the ask, a NO buy costs `100 - bid`. Sizing off the mid overstates edge by half the spread on every entry: harmless while the spread was synthetic, wrong once the book carries a real two-sided quote. Returns nothing for a model INSIDE the spread, which the mid version scored as profitable against a price neither side can trade. |
| `baseline_observations.py` | Uniform record-only observations with one timestamp per forecast snapshot, built from the model's coherent CDF and fresh venue quotes. Corrected compact targets score only complete verified partitions, independently from decision rows, in an explicit `:baseline` cohort; legacy decision CRPS remains separate. A compatible model artifact and a ledger identity are both required. Synthetic composition proof: `tests/unit/execution/test_weather_baseline_aliveness.py`. |

### Quote provenance reference design (closed #2046)

Tag `ref/weather-provenance-2026-08-31` preserves the closed #2046 design: `quote_provenance` / `quote_basis` stamps on every weather signal (the touch a strategy actually priced against, `synthetic` vs `kalshi_live`) plus a shadow-domain quote gate, with `touchable.py` refusing a synthetic touch. It was not merged as a whole; the piece that landed is its freshness gate on `LiveTrader._stamp_quote_metadata` (PR #2014): the raw touch is stamped only when `PaperMarketClient.quote_quality()` reports `fresh`, a stale installed quote is marked `quote_source = "synthetic_stale"` instead of recorded, and a producer-set `quote_basis` is final. Consult the tag before re-deriving any of it.
| `feature_extractor.py` | `WeatherFeatureExtractor` -- 42 features, ensemble uncertainty, monthly normals |
| `trainer.py` | `WeatherTrainer` -- XGBoost training, group-aware split, Optuna tuning, learned precip sigma |
| `market_scanner.py` | `WeatherMarketScanner` -- Kalshi KXHIGH/KXLOW/KXSNOW/KXRAIN discovery, min_edge/min_hours_to_expiry |
| `forecastex_scanner.py` | `ForecastExWeatherScanner` -- explicit unsupported discovery until native ForecastEx product/source binding exists |
| `contract_generator.py` | `generate_paper_contracts()` -- synthetic contract IDs for paper mode |
| `bias_trainer.py` | `train_bias()` -- bootstrap bias corrections from historical data |
| `data/forecast_service.py` | `WeatherForecastService` -- sync-access forecast cache (async refresh), ensemble option |
| `data/openmeteo_fetcher.py` | `OpenMeteoFetcher` -- GFS forecasts via Open-Meteo, all daily vars, file-cached, retry, cache TTL |
| `data/ensemble_fetcher.py` | `EnsembleFetcher` -- 31-member GFS ensemble via Open-Meteo Ensemble API, statistics (mean/std/percentiles/skew) |
| `station_tz.py` | `CITY_TIMEZONES` + `city_timezone(city)` -- the per-station IANA zone that defines the settlement day. Kalshi settles on the observing station's LOCAL calendar day, so both `data/nws_fetcher.py::_local_day_features` (observations) and `data/openmeteo_fetcher.py::request_timezone` (forecasts, and the five sibling model fetchers) resolve through this one map -- previously observations used a 48h UTC window and forecasts hardcoded `America/New_York`, so the two sides were bucketed on different days for 9 of 15 cities. `test_every_station_has_a_timezone` locks `CITY_STATIONS` as a subset. |
| `data/nws_fetcher.py` | `NWSFetcher` -- observation features and legacy synthetic settlement, C-to-F conversion, precipitation/snowfall parsing |
| `data/bias_correction.py` | `BiasCorrector` -- per-city/4-season bias model, JSON save/load, backward compat for 2-season files |
| `data/staleness.py` | `is_stale()`, `latest_available_run()`, `hours_since_fetch()` -- GFS run cycle awareness |
| `bayesian_expert.py` | `WeatherBayesianExpert` -- conjugate normal-normal updating, per-city/variable posterior tracking |
| `bayesian/` | R scripts (`train_weather.R`, `export_posterior.R`) |

### Source-backed offline bias corpus

| Module | Responsibility |
|---|---|
| `corpus.py` | Reparse captured original GFS runs, full-day NWS CLI and finalized venue results into strict station-day pairs. |
| `corpus_training.py` | Date-split bias-only fitting, label-availability purge, untouched holdout receipt and source/parameter revalidation on artifact load. |
| `source_capture.py` | Bounded allowlisted HTTPS capture and immutable raw-byte envelopes. |
| `verified_forecast_service.py` | Original-run capture producer configured from validated artifact bases; standard-time daily aggregation and grid/horizon checks. |

Entry point: `scripts/weather_corpus.py` (`capture`, `import`, `build`, `train-bias`).
Only KMDW NWS daily highs qualify. Current TWC contracts, low/precipitation and
legacy XGBoost outputs remain outside this basis. See
[the source-corpus audit](../../../../docs/audits/2026-09-16-weather-contract-semantics.md#source-backed-offline-corpus-follow-up-2026-09-16).

Standalone compact repricing admission and preserved model-only WeatherMM path:
see `docs/audits/2026-09-17-weather-source-admission.md`.
