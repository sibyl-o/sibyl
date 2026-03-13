# R Setup for Sibyl

R is used in Sibyl for two purposes:
1. **Data ingestion** — NFL play-by-play (nflfastR), MLB stats (baseballr)
2. **Bayesian model training** — brms/cmdstanr/Stan for all 7 domain experts

## Quick Start

```bash
# 1. Install R (Arch Linux)
sudo pacman -S r

# 2. Restore all R packages from renv.lock
cd /home/dro/rice/sibyl
Rscript -e "renv::restore()"

# 3. Install CmdStan (Stan C++ toolchain)
Rscript -e "cmdstanr::install_cmdstan()"

# 4. Verify
Rscript -e "library(brms); cat('brms OK\n')"
Rscript -e "cat('CmdStan:', cmdstanr::cmdstan_version(), '\n')"
```

## Package Inventory

### Data Ingestion (56 packages)

Used by R scripts in `src/sibyl/domains/nfl/ingestion/` and `src/sibyl/domains/mlb/`.

| Package | Purpose |
|---------|---------|
| nflfastR, nflreadr | NFL play-by-play, schedules, injuries, tracking |
| baseballr | MLB Statcast, FanGraphs, Chadwick crosswalk |
| DBI, RPostgres | PostgreSQL connection (localhost:5544) |
| tidyr, dplyr, purrr | Data wrangling |
| jsonlite | JSON export for Python interop |
| xgboost | Feature importance (R-side validation) |
| data.table | Fast large-dataset operations |

### Bayesian Training (6 additional packages + dependencies)

Used by R scripts in `src/sibyl/domains/*/bayesian/train_*.R`.

| Package | Purpose |
|---------|---------|
| brms | Bayesian regression (Stan frontend) |
| cmdstanr | CmdStan interface (faster than rstan) |
| posterior | MCMC diagnostics (Rhat, ESS, draws) |
| arrow | Read/write parquet (Python↔R data bridge) |
| loo | LOO-CV and WAIC model comparison |
| tidyverse | Meta-package (ggplot2, readr, etc.) |

## Bayesian Training Scripts

| Domain | Script | Data Source | Test Mode |
|--------|--------|-------------|-----------|
| NFL | `train_nfl.R` | PostgreSQL (games table) | No |
| Crypto | `train_crypto.R` | `data/crypto/bayesian_training.parquet` | `--test` |
| MLB | `train_mlb.R` | PostgreSQL (mlb_games table) | `--test` |
| NHL | `train_nhl.R` | PostgreSQL (nhl_games table) | `--test` |
| Weather | `train_weather.R` | `data/weather/training_residuals.csv` | No |
| Equities | `train_equities_bayesian.R` | Standalone (synthetic priors) | `--test` |
| Economics | `train_economics_v3.R` | FRED API via jsonlite | `--test` |

### CLI Integration

```bash
# Train Bayesian expert for a domain
sibyl train <domain> --bayesian

# Smoke test with synthetic data (CI-friendly)
sibyl train <domain> --bayesian --bayesian-test

# Economics is Bayesian-only
sibyl train economics --bayesian
```

### Pre-requisite Data Scripts

Some domains need data exported before Bayesian training:

```bash
# Weather: generate GFS residuals CSV
python scripts/generate_weather_residuals.py

# Crypto: export Boruta-selected features from trained XGBoost model
python scripts/export_crypto_bayesian_data.py --model-dir models/crypto_v11
```

## Troubleshooting

**renv::restore() fails on a package**: Try installing from source:
```r
renv::install("package_name", type = "source")
```

**cmdstanr::install_cmdstan() fails**: Ensure C++ toolchain is installed:
```bash
sudo pacman -S gcc make
```

**brms compilation slow**: First model fit compiles Stan code (~1-2 min). Subsequent fits with the same model structure use cached binaries.

**CmdStan not found**: Set the path explicitly:
```r
cmdstanr::set_cmdstan_path("~/.cmdstan/cmdstan-2.36.0")
```
