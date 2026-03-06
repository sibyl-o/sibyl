#!/usr/bin/env Rscript
# Train single-regime distributional Bayesian model for PAYROLLS contracts.
#
# Key design decisions:
#   - K=1: monthly payrolls gives ~72 observations — insufficient for 2 regimes
#   - y = monthly payrolls change (thousands), from PAYEMS first-differences
#   - 9 features focused on labor market leading indicators
#   - Uses single_regime_distributional.stan (shared with CPI)
#
# Parameters: alpha_mu + 9 betas + log_sigma = 11 params / ~72 obs ≈ 6.5 obs/param
#
# Usage:
#   Rscript train_economics_payrolls.R --output models/economics_bayesian_v3/bayesian/per_indicator/payrolls
#   Rscript train_economics_payrolls.R --test  # Smoke test with synthetic data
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
output_dir <- "models/economics_bayesian_v3/bayesian/per_indicator/payrolls"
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

# --- Payrolls-specific features (9 total) ---
PAYROLLS_FEATURE_NAMES <- c(
  "prior_payrolls_k",      # Lagged payrolls change (self-regressive)
  "icsa_4wk_avg",           # 4-week average initial claims (leading indicator #1)
  "icsa_change_4w",         # 4-week change in claims (acceleration)
  "mfg_employment",         # Manufacturing employment level (from MANEMP)
  "ism_pmi",                # ISM manufacturing PMI (from IPMAN proxy)
  "hy_spread",              # High yield spread (credit stress -> hiring freezes)
  "vix",                    # VIX (uncertainty proxy)
  "dxy",                    # Dollar strength (from DTWEXBGS)
  "unemployment_level"      # Unemployment rate (UNRATE, contemporaneous)
)

# --- FRED series needed ---
PAYROLLS_FRED_SERIES <- c(
  "PAYEMS",       # Total Nonfarm Payrolls (SA, thousands) — outcome
  "ICSA",         # Initial Claims (weekly -> monthly avg)
  "MANEMP",       # Manufacturing Employment (SA, thousands)
  "IPMAN",        # Industrial Production: Manufacturing (proxy for ISM PMI)
  "BAMLH0A0HYM2", # ICE BofA High Yield Spread
  "VIXCLS",       # VIX
  "DTWEXBGS",     # Broad Dollar Index
  "UNRATE"        # Unemployment Rate
)

# --- Data loading ---
load_payrolls_fred_data <- function(data_dir = "data/crypto") {
  macro_data <- list()
  for (series_id in PAYROLLS_FRED_SERIES) {
    path <- file.path(data_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    } else {
      cat(sprintf("  WARNING: Missing %s at %s\n", series_id, path))
    }
  }
  if (!"PAYEMS" %in% names(macro_data)) {
    stop("PAYEMS is required for payrolls model training")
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

# Compute 4-week average of ICSA for a given month-end date
icsa_4wk_avg <- function(df, target_date) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  cutoff <- target_date - 28  # ~4 weeks
  mask <- dates >= cutoff & dates <= target_date & !is.na(vals)
  if (sum(mask) < 2) return(NA_real_)
  mean(vals[mask])
}

# Compute 4-week change in ICSA
icsa_change <- function(df, target_date) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])

  recent_mask <- dates <= target_date & !is.na(vals)
  prior_mask <- dates <= (target_date - 28) & !is.na(vals)
  if (!any(recent_mask) || !any(prior_mask)) return(NA_real_)
  recent_val <- vals[max(which(recent_mask))]
  prior_val <- vals[max(which(prior_mask))]
  recent_val - prior_val
}

# --- Build payrolls-specific feature matrix (monthly) ---
build_payrolls_feature_matrix <- function(macro_data) {
  payrolls_df <- macro_data[["PAYEMS"]]
  colnames(payrolls_df) <- tolower(colnames(payrolls_df))
  date_col <- intersect(c("timestamp", "date"), colnames(payrolls_df))[1]
  val_col <- intersect(c("value"), colnames(payrolls_df))[1]

  pay_dates <- as.Date(payrolls_df[[date_col]])
  pay_vals <- as.numeric(payrolls_df[[val_col]])

  # Downsample to monthly (first of each month)
  monthly_idx <- !duplicated(format(pay_dates, "%Y-%m"))
  pay_dates <- pay_dates[monthly_idx]
  pay_vals <- pay_vals[monthly_idx]

  if (length(pay_vals) < 3) stop("Need at least 3 months of PAYEMS data")

  # Outcome: monthly change in payrolls (thousands)
  n_obs <- length(pay_vals) - 1
  y <- diff(pay_vals)  # payrolls_t - payrolls_{t-1}
  dates <- pay_dates[2:length(pay_dates)]

  cat(sprintf("  Payrolls change range: %.0fK to %.0fK, mean=%.0fK\n",
              min(y), max(y), mean(y)))

  # Build feature matrix
  X <- matrix(NA_real_, nrow = n_obs, ncol = length(PAYROLLS_FEATURE_NAMES))
  colnames(X) <- PAYROLLS_FEATURE_NAMES

  cat("  Computing payrolls features per month...\n")
  for (i in 1:n_obs) {
    d <- dates[i]

    # prior_payrolls_k (1-month lag)
    if (i > 1) {
      X[i, "prior_payrolls_k"] <- y[i - 1]
    } else {
      X[i, "prior_payrolls_k"] <- 0.0
    }
    # icsa_4wk_avg
    X[i, "icsa_4wk_avg"] <- icsa_4wk_avg(macro_data[["ICSA"]], d)
    # icsa_change_4w
    X[i, "icsa_change_4w"] <- icsa_change(macro_data[["ICSA"]], d)
    # mfg_employment
    X[i, "mfg_employment"] <- latest_value(macro_data[["MANEMP"]], d)
    # ism_pmi (using IPMAN as proxy)
    X[i, "ism_pmi"] <- latest_value(macro_data[["IPMAN"]], d)
    # hy_spread
    X[i, "hy_spread"] <- latest_value(macro_data[["BAMLH0A0HYM2"]], d)
    # vix
    X[i, "vix"] <- latest_value(macro_data[["VIXCLS"]], d)
    # dxy
    X[i, "dxy"] <- latest_value(macro_data[["DTWEXBGS"]], d)
    # unemployment_level
    X[i, "unemployment_level"] <- latest_value(macro_data[["UNRATE"]], d)
  }

  # Drop rows with NAs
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

  cat(sprintf("  Outcome: mean=%.1fK, sd=%.1fK\n", y_mean, y_sd))

  list(
    X = X_std, y = y_std, N = length(y), P = length(PAYROLLS_FEATURE_NAMES),
    X_means = X_means, X_sds = X_sds,
    y_mean = y_mean, y_sd = y_sd,
    dates = dates
  )
}

# --- Synthetic data for testing ---
generate_payrolls_synthetic <- function(n = 72) {
  set.seed(456)
  P <- length(PAYROLLS_FEATURE_NAMES)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- PAYROLLS_FEATURE_NAMES

  beta <- c(0.3, -0.4, -0.2, 0.15, 0.2, -0.25, -0.1, -0.05, -0.3)
  mu <- X %*% beta + 200  # ~200K jobs/month baseline
  y <- rnorm(n, mean = mu, sd = 100)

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
fit_payrolls_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "single_regime_distributional.stan")

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  stan_vars <- list(
    N = stan_data$N, P = stan_data$P,
    X = stan_data$X, y = stan_data$y
  )

  cat("Fitting payrolls single-regime model (4 chains, 2000 iterations)...\n")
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

# --- Export ---
export_payrolls_posterior <- function(fit, output_dir, stan_data) {
  source(file.path(SCRIPT_DIR, "export_posterior_payrolls.R"))
  export_single_regime_posterior(fit, output_dir, PAYROLLS_FEATURE_NAMES, stan_data,
                                 indicator = "PAYROLLS", model_type = "stan_single_regime_payrolls")
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Economics PAYROLLS Per-Indicator Model Training\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_payrolls_synthetic(n = 72)
} else {
  cat("Loading payrolls-relevant FRED series...\n")
  macro_data <- load_payrolls_fred_data()
  cat("Building payrolls feature matrix...\n")
  stan_data <- build_payrolls_feature_matrix(macro_data)
}

cat(sprintf("\nData: N=%d, P=%d\n", stan_data$N, stan_data$P))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_payrolls_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
print(fit$diagnostic_summary())

# Export
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
export_payrolls_posterior(fit, output_dir, stan_data)

cat("\nDone! Payrolls model artifact saved to: ", output_dir, "\n")
