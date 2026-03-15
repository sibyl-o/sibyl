#!/usr/bin/env Rscript
# train_weather.R -- Fit hierarchical bias model for weather forecasts via brms.
#
# Model:
#   bias ~ forecast_temp + (1|city) + (1|season) + (1|city:season)
#
# Where bias = forecast_temp - observed_temp (GFS residual).
#
# The model learns:
#   - Fixed effect of forecast_temp on bias magnitude (linear calibration)
#   - Per-city random intercepts (systematic city-level bias)
#   - Per-season random intercepts (summer vs winter offset)
#   - City:season interaction (city-specific seasonal patterns)
#
# Input:  CSV with columns: city, season, forecast_temp, observed_temp
# Output: RDS model object + posterior draws exported via export_posterior.R
#
# Usage:
#   Rscript train_weather.R \
#     --data data/weather/training_residuals.csv \
#     --output models/weather_bayesian_v1/bayesian/ \
#     --chains 4 --iter 4000 --warmup 1000 --seed 42
#
# Dependencies: brms, cmdstanr (or rstan), tidyverse, jsonlite

suppressPackageStartupMessages({
  library(brms)
  library(tidyverse)
  library(jsonlite)
})

# -- Parse arguments --------------------------------------------------------

args <- commandArgs(trailingOnly = TRUE)

parse_arg <- function(flag, default = NULL) {
  idx <- which(args == flag)
  if (length(idx) == 0) return(default)
  return(args[idx + 1])
}

data_path   <- parse_arg("--data", "data/weather/training_residuals.csv")
output_dir  <- parse_arg("--output", "models/weather_bayesian_v1/bayesian/")
n_chains    <- as.integer(parse_arg("--chains", "4"))
n_iter      <- as.integer(parse_arg("--iter", "4000"))
n_warmup    <- as.integer(parse_arg("--warmup", "1000"))
seed        <- as.integer(parse_arg("--seed", "42"))

dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

cat(sprintf("Training weather Bayesian model\n"))
cat(sprintf("  Data:    %s\n", data_path))
cat(sprintf("  Output:  %s\n", output_dir))
cat(sprintf("  Chains:  %d  Iter: %d  Warmup: %d  Seed: %d\n",
            n_chains, n_iter, n_warmup, seed))

# -- Load and prepare data --------------------------------------------------

df <- read_csv(data_path, show_col_types = FALSE)

# Compute bias (residual): positive = GFS over-predicts
df <- df %>%
  mutate(
    bias = forecast_temp - observed_temp,
    city = factor(city),
    season = factor(season, levels = c("winter", "summer"))
  )

cat(sprintf("\nData summary: %d rows, %d cities, %d seasons\n",
            nrow(df), n_distinct(df$city), n_distinct(df$season)))
cat(sprintf("Bias: mean=%.2f, sd=%.2f, range=[%.1f, %.1f]\n",
            mean(df$bias), sd(df$bias), min(df$bias), max(df$bias)))

# -- Priors -----------------------------------------------------------------
#
# Weakly informative priors appropriate for temperature bias:
#   - Intercept: N(0, 10) -- bias could be +/- 20F but usually < 5F
#   - forecast_temp: N(0, 0.1) -- small slope (bias ~ constant)
#   - sd(city): half-N(0, 5) -- city effects up to ~10F
#   - sd(season): half-N(0, 5) -- seasonal effects
#   - sd(city:season): half-N(0, 3) -- interaction smaller
#   - sigma (residual): half-N(0, 5) -- observation noise

priors <- c(
  prior(normal(0, 10),       class = "Intercept"),
  prior(normal(0, 0.1),      class = "b", coef = "forecast_temp"),
  prior(cauchy(0, 5),         class = "sd", group = "city"),
  prior(cauchy(0, 5),         class = "sd", group = "season"),
  prior(cauchy(0, 3),         class = "sd", group = "city:season"),
  prior(cauchy(0, 5),         class = "sigma")
)

# -- Fit model --------------------------------------------------------------

cat("\nFitting brms model...\n")

fit <- brm(
  formula = bias ~ forecast_temp + (1 | city) + (1 | season) + (1 | city:season),
  data    = df,
  family  = gaussian(),
  prior   = priors,
  chains  = n_chains,
  iter    = n_iter,
  warmup  = n_warmup,
  seed    = seed,
  cores   = n_chains,
  control = list(adapt_delta = 0.95, max_treedepth = 12),
  file    = file.path(output_dir, "brms_weather_bias")
)

cat("\nModel summary:\n")
print(summary(fit))

# -- Diagnostics ------------------------------------------------------------

rhat_vals  <- rhat(fit)
ess_bulk   <- neff_ratio(fit)
max_rhat   <- max(rhat_vals, na.rm = TRUE)

cat(sprintf("\nDiagnostics:\n"))
cat(sprintf("  Max Rhat:     %.4f (target < 1.01)\n", max_rhat))
cat(sprintf("  Min ESS ratio: %.4f (target > 0.1)\n", min(ess_bulk, na.rm = TRUE)))

# LOO cross-validation
loo_result <- loo(fit)
cat(sprintf("  LOO-ELPD:     %.2f (se=%.2f)\n",
            loo_result$estimates["elpd_loo", "Estimate"],
            loo_result$estimates["elpd_loo", "SE"]))

# Check convergence before saving
if (max_rhat > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max_rhat, 4),
             "— not saving model artifact"))
}

# -- Save model (only after convergence check passes) -------------------------

saveRDS(fit, file.path(output_dir, "brms_weather_bias.rds"))
cat(sprintf("\nModel saved to %s\n", file.path(output_dir, "brms_weather_bias.rds")))

# -- Export posterior draws --------------------------------------------------
# Delegate to export_posterior.R for clean JSON artifact generation

# Try multiple paths to find export_posterior.R
export_script <- "src/sibyl/domains/weather/bayesian/export_posterior.R"
if (!file.exists(export_script)) {
  # Fallback: same directory as this script (multiple detection methods)
  this_dir <- NULL

  # Method 1: this.path package (most reliable if available)
  if (is.null(this_dir) && requireNamespace("this.path", quietly = TRUE)) {
    this_dir <- tryCatch(this.path::this.dir(), error = function(e) NULL)
  }

  # Method 2: sys.frame(1)$ofile (works when source()'d)
  if (is.null(this_dir)) {
    this_dir <- tryCatch(dirname(sys.frame(1)$ofile), error = function(e) NULL)
  }

  # Method 3: --file= argument (works when called via Rscript)
  if (is.null(this_dir)) {
    cmd_args <- commandArgs(trailingOnly = FALSE)
    file_arg <- grep("^--file=", cmd_args, value = TRUE)
    if (length(file_arg) > 0) {
      this_dir <- dirname(sub("^--file=", "", file_arg[1]))
    }
  }

  # Method 4: fall back to working directory
  if (is.null(this_dir) || !nzchar(this_dir)) {
    this_dir <- getwd()
  }

  export_script <- file.path(this_dir, "export_posterior.R")
}

if (file.exists(export_script)) {
  cat(sprintf("\nRunning export_posterior.R...\n"))
  source(export_script)
  export_posterior(fit, output_dir, df)
} else {
  cat(sprintf("\nWARNING: export_posterior.R not found at %s\n", export_script))
  cat("Run export_posterior.R manually to generate posterior.json\n")
}

cat("\nDone.\n")
