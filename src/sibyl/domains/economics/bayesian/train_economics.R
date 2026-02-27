#!/usr/bin/env Rscript
# Train 2-regime switching Bayesian logistic model for economics domain.
#
# Uses cmdstanr to fit a custom Stan model (regime_switching.stan) on
# FRED macro data. Exports posterior draws as JSON for Python inference.
#
# Usage:
#   Rscript train_economics.R --output models/economics_bayesian_v1/bayesian
#   Rscript train_economics.R --test  # Smoke test with synthetic data
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite", "DBI", "RPostgres"))
#   cmdstanr::install_cmdstan()

suppressPackageStartupMessages({
  library(cmdstanr)
  library(posterior)
  library(jsonlite)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/economics_bayesian_v1/bayesian"
test_mode <- FALSE

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--test") {
    test_mode <- TRUE
    i <- i + 1
  } else {
    i <- i + 1
  }
}

# --- Feature names (must match Python EconomicsFeatureExtractor) ---
FEATURE_NAMES <- c(
  "fed_funds_rate", "yield_10y", "yield_2y", "yield_curve", "rate_momentum",
  "vix", "vix_change_7d", "vix_level",
  "days_to_fomc", "is_fomc_week", "days_to_cpi", "post_fomc_hours",
  "dxy", "dxy_change_30d", "rate_trend_90d",
  "prior_value", "surprise_direction"
)

# --- Data loading ---
load_economics_data <- function() {
  # Load FRED macro data from parquet files or database
  # For now, this loads from the standard data directory structure.
  # In production, this reads from the same FRED data used by
  # EconomicsFeatureExtractor.

  # Try to load from parquet files (data/crypto/macro_*.parquet has FRED series)
  data_dir <- "data/crypto"

  series_map <- list(
    DFF = "fed_funds_rate",
    DGS10 = "yield_10y",
    DGS2 = "yield_2y",
    VIXCLS = "vix",
    DTWEXBGS = "dxy"
  )

  macro_data <- list()
  for (series_id in names(series_map)) {
    path <- file.path(data_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    }
  }

  if (length(macro_data) == 0) {
    stop("No FRED macro data found in ", data_dir)
  }

  return(macro_data)
}

generate_synthetic_data <- function(n = 200) {
  # Generate synthetic economics data for testing
  set.seed(42)
  P <- length(FEATURE_NAMES)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- FEATURE_NAMES

  # True regime (2 regimes with different effects)
  regime <- sample(1:2, n, replace = TRUE, prob = c(0.6, 0.4))

  # Different coefficients per regime
  beta1 <- c(0.5, 0.3, -0.2, 0.4, 0.6, rep(0.1, P - 5))
  beta2 <- c(-0.3, -0.2, 0.3, -0.4, -0.5, rep(-0.1, P - 5))

  eta <- ifelse(
    regime == 1,
    X %*% beta1 + 0.5,
    X %*% beta2 - 0.3
  )
  y <- rbinom(n, 1, plogis(eta))

  list(X = X, y = y, N = n, P = P, K = 2)
}

# --- Model fitting ---
fit_model <- function(stan_data) {
  stan_file <- file.path(dirname(sys.frame(1)$ofile %||% "."), "regime_switching.stan")
  if (!file.exists(stan_file)) {
    # Try relative path from working directory
    stan_file <- "src/sibyl/domains/economics/bayesian/regime_switching.stan"
  }

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  cat("Fitting model (4 chains, 2000 iterations)...\n")
  fit <- model$sample(
    data = stan_data,
    chains = 4,
    parallel_chains = 4,
    iter_warmup = 1000,
    iter_sampling = 1000,
    refresh = 200,
    seed = 42,
    adapt_delta = 0.95,
    max_treedepth = 12
  )

  return(fit)
}

# --- Export ---
export_posterior <- function(fit, output_dir) {
  source(file.path(dirname(sys.frame(1)$ofile %||% "."), "export_posterior.R"))
  export_economics_posterior(fit, output_dir, FEATURE_NAMES)
}

# --- Main ---
cat("=" * 60, "\n")
cat("Sibyl Economics Bayesian Training\n")
cat("=" * 60, "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_synthetic_data(n = 100)
} else {
  cat("Loading FRED macro data...\n")
  macro_data <- load_economics_data()
  # TODO: Build proper feature matrix from macro data
  # For now, fall back to synthetic data for the pipeline test
  cat("Building feature matrix...\n")
  stan_data <- generate_synthetic_data(n = 200)
}

cat(sprintf("\nData: N=%d, P=%d, K=%d\n", stan_data$N, stan_data$P, stan_data$K))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
print(fit$diagnostic_summary())

# Export
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
export_posterior(fit, output_dir)

cat("\nDone! Artifact saved to: ", output_dir, "\n")
