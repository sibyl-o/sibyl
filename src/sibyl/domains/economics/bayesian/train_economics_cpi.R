#!/usr/bin/env Rscript
# Train single-regime distributional Bayesian model for CPI contracts.
#
# Key design decisions:
#   - K=1: monthly CPI gives ~72 observations — insufficient for 2 regimes
#   - y = original BLS headline CPI-U SA MoM%, as reported to one decimal
#   - 6 features focused on inflation expectations (breakevens, DXY, HY spread)
#   - Uses single_regime_distributional.stan (simpler posterior geometry)
#
# Parameters: alpha_mu + 6 betas + log_sigma = 8 params / 72 obs ≈ 9 obs/param
#
# Usage:
#   SIBYL_PYTHON=.venv/bin/python Rscript train_economics_cpi.R --original-releases releases.json
#   Rscript train_economics_cpi.R --test  # Smoke test with synthetic data
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite", "arrow"))
#   cmdstanr::install_cmdstan()

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/economics_cpi_mom_v1/bayesian/per_indicator/cpi"
original_releases_path <- NULL
test_mode <- FALSE

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--original-releases" && i < length(args)) {
    original_releases_path <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--test") {
    test_mode <- TRUE
    i <- i + 1
  } else {
    i <- i + 1
  }
}

if (!test_mode && is.null(original_releases_path)) {
  stop("--original-releases is required; revised FRED CPI cannot define this target")
}

suppressPackageStartupMessages({
  library(cmdstanr)
  library(posterior)
  library(jsonlite)
})

# --- CPI-specific features (6 total) ---
CPI_FEATURE_NAMES <- c(
  "breakeven_10y",      # Market-implied inflation expectations (10Y TIPS spread)
  "breakeven_5y5y",     # 5Y5Y forward inflation expectations
  "prior_cpi_mom",      # Previous original monthly CPI release
  "dxy",                # Dollar index (strong $ → lower imported inflation)
  "hy_spread",          # High-yield spread (credit stress → demand-side disinflation)
  "vix"                 # VIX (uncertainty, correlated with commodity price swings)
)

# --- FRED series needed ---
CPI_FRED_SERIES <- c(
  "T10YIE",    # 10Y Breakeven Inflation Rate
  "T5YIFR",    # 5Y5Y Forward Inflation Rate
  "DTWEXBGS",  # Broad Dollar Index (DXY proxy)
  "BAMLH0A0HYM2",  # ICE BofA High Yield Spread
  "VIXCLS"     # VIX
)

# --- Data loading ---
load_cpi_fred_data <- function(data_dir = "data/crypto") {
  macro_data <- list()
  for (series_id in CPI_FRED_SERIES) {
    path <- file.path(data_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    } else {
      cat(sprintf("  WARNING: Missing %s at %s\n", series_id, path))
    }
  }
  return(macro_data)
}

# --- Helper functions (same as v2) ---
latest_value <- function(df, target_date) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  mask <- dates <= target_date & !is.na(vals)
  if (!any(mask)) return(NA_real_)
  vals[max(which(mask))]
}

change_value <- function(df, target_date, lookback) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  mask <- dates <= target_date & !is.na(vals)
  idx <- which(mask)
  if (length(idx) < lookback + 1) return(NA_real_)
  vals[idx[length(idx)]] - vals[idx[length(idx) - lookback]]
}

# --- Build CPI-specific feature matrix (monthly) ---
build_cpi_feature_matrix <- function(macro_data, original_releases) {
  observations <- prepare_cpi_targets(original_releases)
  y <- observations$value
  dates <- observations$feature_date
  n_obs <- length(y)
  X <- matrix(NA_real_, nrow = n_obs, ncol = length(CPI_FEATURE_NAMES))
  colnames(X) <- CPI_FEATURE_NAMES
  for (i in seq_len(n_obs)) {
    d <- dates[i]
    X[i, "breakeven_10y"] <- latest_value(macro_data[["T10YIE"]], d)
    X[i, "breakeven_5y5y"] <- latest_value(macro_data[["T5YIFR"]], d)
    X[i, "prior_cpi_mom"] <- observations$prior_cpi_mom[i]
    X[i, "dxy"] <- latest_value(macro_data[["DTWEXBGS"]], d)
    X[i, "hy_spread"] <- latest_value(macro_data[["BAMLH0A0HYM2"]], d)
    X[i, "vix"] <- latest_value(macro_data[["VIXCLS"]], d)
  }

  # Drop rows with NAs (mainly early rows missing breakeven data)
  complete <- complete.cases(X)
  X <- X[complete, , drop = FALSE]
  y <- y[complete]
  dates <- dates[complete]

  cat(sprintf("  After dropping incomplete: %d monthly observations\n", length(y)))
  if (length(y) < 30) {
    stop("Too few complete observations (", length(y), ") — need at least 30")
  }

  # Standardize
  X_means <- colMeans(X)
  X_sds <- apply(X, 2, sd)
  X_sds[X_sds < 1e-10] <- 1.0
  X_std <- scale(X, center = X_means, scale = X_sds)

  y_mean <- mean(y)
  y_sd <- sd(y)
  if (y_sd < 1e-10) y_sd <- 1.0
  y_std <- (y - y_mean) / y_sd

  cat(sprintf("  Outcome: mean=%.3f%%, sd=%.3f%%\n", y_mean, y_sd))

  list(
    X = X_std, y = y_std, N = length(y), P = length(CPI_FEATURE_NAMES),
    X_means = X_means, X_sds = X_sds,
    y_mean = y_mean, y_sd = y_sd,
    dates = dates,
    target_contract = CPI_MOM_TARGET,
    training_provenance = "bls_original_release",
    training_release_hashes = observations$content_sha256[complete],
    feature_vintage = "revised_fred_history_not_original_release_vintages"
  )
}

# --- Synthetic data for testing ---
generate_cpi_synthetic <- function(n = 72) {
  set.seed(123)
  P <- length(CPI_FEATURE_NAMES)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- CPI_FEATURE_NAMES

  beta <- c(0.3, 0.2, 0.5, -0.2, 0.1, 0.05)  # breakeven strongest
  mu <- X %*% beta + 0.2  # synthetic monthly scale; never serving-compatible
  y <- rnorm(n, mean = mu, sd = 0.3)

  list(X = X, y = as.numeric(y), N = n, P = P,
       X_means = colMeans(X), X_sds = apply(X, 2, sd),
       y_mean = mean(y), y_sd = sd(y),
       target_contract = CPI_MOM_TARGET, training_provenance = "synthetic")
}

# --- Resolve script directory ---
SCRIPT_DIR <- tryCatch({
  dirname(normalizePath(sys.frame(1)$ofile))
}, error = function(e) {
  args <- commandArgs(trailingOnly = FALSE)
  file_arg <- grep("^--file=", args, value = TRUE)
  if (length(file_arg) > 0) {
    dirname(normalizePath(sub("^--file=", "", file_arg[1])))
  } else {
    normalizePath("src/sibyl/domains/economics/bayesian")
  }
})

source(file.path(SCRIPT_DIR, "cpi_original_releases.R"))

# --- Model fitting ---
fit_cpi_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "single_regime_distributional.stan")

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  stan_vars <- list(
    N = stan_data$N, P = stan_data$P,
    X = stan_data$X, y = stan_data$y
  )

  cat("Fitting CPI single-regime model (4 chains, 2000 iterations)...\n")
  fit <- model$sample(
    data = stan_vars,
    chains = 4,
    parallel_chains = 4,
    iter_warmup = 1000,
    iter_sampling = 1000,
    refresh = 100,
    seed = 42,
    adapt_delta = 0.95,
    max_treedepth = 12,
    init = 0
  )

  return(fit)
}

# --- Export (for single-regime model) ---
export_cpi_posterior <- function(fit, output_dir, stan_data) {
  source(file.path(SCRIPT_DIR, "export_posterior_cpi.R"))
  export_single_regime_posterior(fit, output_dir, CPI_FEATURE_NAMES, stan_data)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Economics CPI Per-Indicator Model Training\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_cpi_synthetic(n = 72)
} else {
  original_releases <- load_cpi_original_releases(original_releases_path)
  cat("Loading CPI-relevant FRED covariates (revised historical vintages)...\n")
  macro_data <- load_cpi_fred_data()
  cat("Building CPI feature matrix...\n")
  stan_data <- build_cpi_feature_matrix(macro_data, original_releases)
}

cat(sprintf("\nData: N=%d, P=%d\n", stan_data$N, stan_data$P))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_cpi_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
print(fit$diagnostic_summary())

# Export
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
export_cpi_posterior(fit, output_dir, stan_data)

cat("\nDone! CPI model artifact saved to: ", output_dir, "\n")
