#!/usr/bin/env Rscript
# Train single-regime distributional Bayesian model for GDP contracts.
#
# Key design decisions:
#   - K=1: quarterly GDP gives ~24 observations — insufficient for 2 regimes
#   - y = real GDP QoQ annualized growth (%) from GDPC1 first-differences
#   - 6 features focused on leading indicators and financial conditions
#   - Uses single_regime_distributional.stan (shared with CPI, PAYROLLS)
#
# Parameters: alpha_mu + 6 betas + log_sigma = 8 params / ~24 obs ≈ 3 obs/param
# This is tight — use stronger priors (adapt_delta=0.99, max_treedepth=15).
#
# Usage:
#   Rscript train_economics_gdp.R --output models/economics_bayesian_v3/bayesian/per_indicator/gdp
#   Rscript train_economics_gdp.R --test  # Smoke test with synthetic data
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite", "arrow"))
#   cmdstanr::install_cmdstan()

suppressPackageStartupMessages({
  library(cmdstanr)
  library(posterior)
  library(jsonlite)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/economics_bayesian_v3/bayesian/per_indicator/gdp"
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

# --- GDP-specific features (6 total) ---
GDP_FEATURE_NAMES <- c(
  "prior_gdp_qoq",     # Lagged GDP QoQ growth (persistence/momentum)
  "yield_curve",        # 10Y-2Y spread (classic recession predictor, Estrella & Mishkin 1998)
  "ism_pmi",            # ISM manufacturing PMI proxy (from IPMAN, leads 1-2 quarters)
  "icsa_level",         # Initial claims level (labor market proxy)
  "hy_spread",          # High yield spread (credit conditions, Gilchrist & Zakrajsek 2012)
  "vix"                 # VIX (financial uncertainty)
)

# --- FRED series needed ---
GDP_FRED_SERIES <- c(
  "GDPC1",         # Real GDP (billions chained 2017$, SA, quarterly) — outcome
  "DGS10",         # 10-Year Treasury Constant Maturity Rate (daily → quarterly avg)
  "DGS2",          # 2-Year Treasury Constant Maturity Rate (daily → quarterly avg)
  "IPMAN",         # Industrial Production: Manufacturing (monthly → quarterly avg)
  "ICSA",          # Initial Claims (weekly → quarterly avg)
  "BAMLH0A0HYM2",  # ICE BofA High Yield Spread
  "VIXCLS"         # VIX
)

# --- Data loading ---
load_gdp_fred_data <- function(data_dir = "data/crypto") {
  macro_data <- list()
  for (series_id in GDP_FRED_SERIES) {
    path <- file.path(data_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    } else {
      cat(sprintf("  WARNING: Missing %s at %s\n", series_id, path))
    }
  }
  if (!"GDPC1" %in% names(macro_data)) {
    stop("GDPC1 is required for GDP model training")
  }
  return(macro_data)
}

# --- Helper functions ---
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

# Compute quarterly average of a daily/weekly series within the quarter ending at target_date
quarterly_avg <- function(df, target_date) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  cutoff <- target_date - 90  # ~1 quarter
  mask <- dates >= cutoff & dates <= target_date & !is.na(vals)
  if (sum(mask) < 5) return(NA_real_)
  mean(vals[mask])
}

# --- Build GDP-specific feature matrix (quarterly) ---
build_gdp_feature_matrix <- function(macro_data) {
  gdp_df <- macro_data[["GDPC1"]]
  colnames(gdp_df) <- tolower(colnames(gdp_df))
  date_col <- intersect(c("timestamp", "date"), colnames(gdp_df))[1]
  val_col <- intersect(c("value"), colnames(gdp_df))[1]

  gdp_dates <- as.Date(gdp_df[[date_col]])
  gdp_vals <- as.numeric(gdp_df[[val_col]])

  # GDPC1 is already quarterly — remove any duplicates
  quarterly_idx <- !duplicated(format(gdp_dates, "%Y-%m"))
  gdp_dates <- gdp_dates[quarterly_idx]
  gdp_vals <- gdp_vals[quarterly_idx]

  if (length(gdp_vals) < 3) stop("Need at least 3 quarters of GDPC1 data")

  # Outcome: QoQ annualized real GDP growth (%)
  # growth_qoq_ann = ((GDP_t / GDP_{t-1})^4 - 1) * 100
  n_obs <- length(gdp_vals) - 1
  y <- numeric(n_obs)
  dates <- gdp_dates[2:length(gdp_dates)]

  for (i in 1:n_obs) {
    ratio <- gdp_vals[i + 1] / gdp_vals[i]
    if (ratio > 0) {
      y[i] <- (ratio^4 - 1.0) * 100.0
    }
  }

  cat(sprintf("  GDP QoQ Ann. range: %.1f%% to %.1f%%, mean=%.1f%%\n",
              min(y), max(y), mean(y)))

  # Build feature matrix
  X <- matrix(NA_real_, nrow = n_obs, ncol = length(GDP_FEATURE_NAMES))
  colnames(X) <- GDP_FEATURE_NAMES

  cat("  Computing GDP features per quarter...\n")
  for (i in 1:n_obs) {
    d <- dates[i]

    # prior_gdp_qoq (1-quarter lag)
    if (i > 1) {
      X[i, "prior_gdp_qoq"] <- y[i - 1]
    } else {
      X[i, "prior_gdp_qoq"] <- 0.0
    }
    # yield_curve = DGS10 - DGS2 (quarterly average)
    dgs10 <- quarterly_avg(macro_data[["DGS10"]], d)
    dgs2 <- quarterly_avg(macro_data[["DGS2"]], d)
    if (!is.na(dgs10) && !is.na(dgs2)) {
      X[i, "yield_curve"] <- dgs10 - dgs2
    }
    # ism_pmi (IPMAN as proxy — monthly series, use latest value not quarterly avg)
    X[i, "ism_pmi"] <- latest_value(macro_data[["IPMAN"]], d)
    # icsa_level (quarterly average of initial claims)
    X[i, "icsa_level"] <- quarterly_avg(macro_data[["ICSA"]], d)
    # hy_spread (quarterly average)
    X[i, "hy_spread"] <- quarterly_avg(macro_data[["BAMLH0A0HYM2"]], d)
    # vix (quarterly average)
    X[i, "vix"] <- quarterly_avg(macro_data[["VIXCLS"]], d)
  }

  # Drop rows with NAs
  complete <- complete.cases(X)
  X <- X[complete, , drop = FALSE]
  y <- y[complete]
  dates <- dates[complete]

  cat(sprintf("  After dropping incomplete: %d quarterly observations\n", length(y)))
  if (length(y) < 12) {
    stop("Too few complete observations (", length(y), ") — need at least 12")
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

  cat(sprintf("  Outcome: mean=%.2f%%, sd=%.2f%%\n", y_mean, y_sd))

  list(
    X = X_std, y = y_std, N = length(y), P = length(GDP_FEATURE_NAMES),
    X_means = X_means, X_sds = X_sds,
    y_mean = y_mean, y_sd = y_sd,
    dates = dates
  )
}

# --- Synthetic data for testing ---
generate_gdp_synthetic <- function(n = 24) {
  set.seed(789)
  P <- length(GDP_FEATURE_NAMES)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- GDP_FEATURE_NAMES

  beta <- c(0.3, 0.2, 0.15, -0.25, -0.2, -0.1)
  mu <- X %*% beta + 2.0  # ~2% baseline growth
  y <- rnorm(n, mean = mu, sd = 2.0)

  list(X = X, y = as.numeric(y), N = n, P = P,
       X_means = colMeans(X), X_sds = apply(X, 2, sd),
       y_mean = mean(y), y_sd = sd(y))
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

# --- Model fitting ---
# Stronger regularization for small sample (adapt_delta=0.99, treedepth=15)
fit_gdp_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "single_regime_distributional.stan")

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  stan_vars <- list(
    N = stan_data$N, P = stan_data$P,
    X = stan_data$X, y = stan_data$y
  )

  cat("Fitting GDP single-regime model (4 chains, 2000 iterations, strong regularization)...\n")
  fit <- model$sample(
    data = stan_vars,
    chains = 4,
    parallel_chains = 4,
    iter_warmup = 1000,
    iter_sampling = 1000,
    refresh = 100,
    seed = 42,
    adapt_delta = 0.99,
    max_treedepth = 15,
    init = 0
  )

  return(fit)
}

# --- Export ---
export_gdp_posterior <- function(fit, output_dir, stan_data) {
  source(file.path(SCRIPT_DIR, "export_posterior_gdp.R"))
  export_single_regime_posterior(fit, output_dir, GDP_FEATURE_NAMES, stan_data,
                                 indicator = "GDP", model_type = "stan_single_regime_gdp")
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Economics GDP Per-Indicator Model Training\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_gdp_synthetic(n = 24)
} else {
  cat("Loading GDP-relevant FRED series...\n")
  macro_data <- load_gdp_fred_data()
  cat("Building GDP feature matrix...\n")
  stan_data <- build_gdp_feature_matrix(macro_data)
}

cat(sprintf("\nData: N=%d, P=%d\n", stan_data$N, stan_data$P))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_gdp_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
print(fit$diagnostic_summary())

# Export
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
export_gdp_posterior(fit, output_dir, stan_data)

cat("\nDone! GDP model artifact saved to: ", output_dir, "\n")
