# Weather Domain

Sixth domain plugin. Bias-corrected GFS forecasts for Kalshi weather contracts (daily high, daily low, snowfall). No ML -- uses statistical forecast bias correction with normal CDF probability.

## Model Architecture

```
Contract ID ──▶ WeatherContractParser
                     │
          ┌──────────┼──────────┐
          ▼          ▼          ▼
     KXHIGH-*    KXLOW-*   KXSNOW-*
     daily_high  daily_low  snowfall
          │          │          │
          └──────────┼──────────┘
                     ▼
          WeatherPredictionModel
                     │
          ┌──────────┴──────────┐
          ▼                     ▼
   OpenMeteoFetcher        BiasCorrector
   (GFS forecast)         (per-city/season)
          │                     │
          └──────────┬──────────┘
                     ▼
            corrected_temp, sigma
                     │
                     ▼
            P(temp > threshold) = 1 - Phi(z)
            via math.erfc (no scipy)
```

### Edge Source

GFS has systematic per-city, per-season biases that raw market prices do not fully account for:
- Under-predicts summer highs in desert cities (PHX, DFW)
- Over-predicts lows in cities with marine influence (SFO, SEA)

## Contract Parser Patterns (3)

| Pattern | Type | Example |
|---------|------|---------|
| `KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}` | daily_high | `KXHIGH-26JAN15-CHI-T35` |
| `KXLOW-{YY}{MON}{DD}-{CITY}-T{TEMP}` | daily_low | `KXLOW-26JAN15-NYC-T20` |
| `KXSNOW-{YY}{MON}{DD}-{CITY}-S{INCHES}` | snowfall | `KXSNOW-26JAN15-CHI-S6` |

## Supported Cities (15)

```
NYC  CHI  LAX  DFW  DEN  MIA  PHX  SEA
ATL  BOS  MSP  DTW  STL  SFO  DCA
```

`SFO` is marked unreliable (marine layer causes large GFS errors).

## Data Sources

| Source | API | Auth | Usage |
|--------|-----|------|-------|
| Open-Meteo GFS | `api.open-meteo.com/v1/gfs` | None (free) | Forecast high/low temperatures |
| Open-Meteo Historical | `historical-forecast-api.open-meteo.com` | None (free) | Historical forecasts for bias training |
| NWS Observations | `api.weather.gov` | None (free) | Settlement source (actual temperatures) |

Forecast data is file-cached per city-date to avoid redundant API calls.

## Bias Correction

| Parameter | Description |
|-----------|-------------|
| `bias_mean` | Mean(GFS - NWS) in Fahrenheit |
| `bias_std` | Std(GFS - NWS) = forecast uncertainty |
| `n_observations` | Training sample count per city/season |
| Season split | Summer (May-Sep) vs Winter (Oct-Apr) |

Correction: `corrected_temp = forecast_temp - bias_mean`, `sigma = bias_std`

Defaults: `bias_mean=0.0`, `sigma=3.5 (summer) / 4.5 (winter)` -- conservative until trained.

## Confidence Model

Confidence = 0.4 * signal_strength + 0.3 * precision + 0.3 * observation_factor

- Signal strength: `abs(probability - 0.5) * 2`
- Precision: `1 - sigma / 10`
- Observation factor: `min(1, n_obs / 100)`

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `WeatherDomainPlugin` -- 2 feature health groups (forecast, bias) |
| `parser.py` | `WeatherContractParser` -- 3 regex patterns (high/low/snow) |
| `model.py` | `WeatherPredictionModel` -- bias-corrected GFS, normal CDF |
| `data/openmeteo_fetcher.py` | `OpenMeteoFetcher` -- GFS forecasts via Open-Meteo, file-cached |
| `data/nws_fetcher.py` | `NWSFetcher` -- NWS observations (settlement source), C-to-F conversion |
| `data/bias_correction.py` | `BiasCorrector` -- per-city/season bias model, JSON save/load |
| `bayesian_expert.py` | `WeatherBayesianExpert` -- conjugate normal-normal updating, per-city/variable posterior tracking |
| `bayesian/` | R scripts (`train_weather.R`, `export_posterior.R`) |
