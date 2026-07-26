#!/usr/bin/env Rscript
# Train 2-regime switching DISTRIBUTIONAL Bayesian model for economics domain.
#
# V3 improvements over v2:
#   - max_treedepth = 14 (from 12) — quadruples max trajectory length
#   - adapt_delta = 0.97 (from 0.95) — smaller step sizes, more careful exploration
#   - iter_warmup = 1500 (from 1000) — more adaptation time
#   - iter_sampling = 1500 (from 1000) — more draws for higher ESS
#
# V2 features retained:
#   - 15 trainable features, all 17 FRED series
#   - Continuous outcome: change in fed funds rate at next FOMC
#   - Uses regime_switching_distributional.stan (Normal(mu, sigma) per regime)
#   - Constant sigma per regime (not feature-dependent)
#
# Targets: ESS_min > 1200, Rhat < 1.005, treedepth hits < 10%, 0 divergences
#
# Usage:
#   Rscript train_economics_v3.R --output models/economics_bayesian_v3/bayesian
#   Rscript train_economics_v3.R --test  # Smoke test with synthetic data
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite", "nanoparquet"))
#   cmdstanr::install_cmdstan()
#
# Parquet reads use nanoparquet (pure C, zero system deps), NOT arrow: the
# libarrow C++ toolchain breaks on every R minor upgrade (the 4.6.1 install of
# 2026-06-24 silently killed this trainer for a month — P0-2), whereas
# nanoparquet installs in seconds and reads pandas/pyarrow-written files fine.
# Same rationale as r_strategies/_common.R.

suppressPackageStartupMessages({
  library(cmdstanr)
  library(posterior)
  library(jsonlite)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/economics_bayesian_v3/bayesian"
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

# --- Feature names (32 trainable, matching Python EconomicsFeatureExtractor) ---
# Excludes 18 runtime-only features: nowcast (4), consensus_v2 (4), fedwatch (4), fed_llm (6)
FEATURE_NAMES_V2 <- c(
  # Rates (5)
  "fed_funds_rate", "yield_10y", "yield_2y", "yield_curve", "rate_momentum",
  # Volatility (2)
  "vix", "vix_change_7d",
  # Calendar (2)
  "days_to_fomc", "is_fomc_week",
  # Dollar + Credit (2)
  "dxy", "hy_spread",
  # Inflation Expectations (2)
  "breakeven_10y", "breakeven_5y5y",
  # Prior Actuals (2)
  "prior_cpi_yoy", "prior_unemployment"
)

# --- All 17 FRED series for loading ---
FRED_SERIES <- c(
  "DFF", "DGS10", "DGS2", "VIXCLS", "DTWEXBGS",
  "ICSA", "CCSA", "MANEMP", "IPMAN", "T10YIE", "T5YIFR",
  "BAMLH0A0HYM2", "UNRATE", "CPIAUCSL", "GDPC1", "PAYEMS", "PCE"
)

# --- FOMC meeting dates (2018-2027) ---
FOMC_DATES <- as.Date(c(
  # 2018
  "2018-01-31", "2018-03-21", "2018-05-02", "2018-06-13",
  "2018-08-01", "2018-09-26", "2018-11-08", "2018-12-19",
  # 2019
  "2019-01-30", "2019-03-20", "2019-05-01", "2019-06-19",
  "2019-07-31", "2019-09-18", "2019-10-30", "2019-12-11",
  # 2020
  "2020-01-29", "2020-03-03", "2020-03-15", "2020-04-29",
  "2020-06-10", "2020-07-29", "2020-09-16", "2020-11-05", "2020-12-16",
  # 2021
  "2021-01-27", "2021-03-17", "2021-04-28", "2021-06-16",
  "2021-07-28", "2021-09-22", "2021-11-03", "2021-12-15",
  # 2022
  "2022-01-26", "2022-03-16", "2022-05-04", "2022-06-15",
  "2022-07-27", "2022-09-21", "2022-11-02", "2022-12-14",
  # 2023
  "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14",
  "2023-07-26", "2023-09-20", "2023-11-01", "2023-12-13",
  # 2024
  "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12",
  "2024-07-31", "2024-09-18", "2024-11-07", "2024-12-18",
  # 2025
  "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
  "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-17",
  # 2026
  "2026-01-28", "2026-03-18", "2026-05-06", "2026-06-17",
  "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-16",
  # 2027
  "2027-01-27", "2027-03-17", "2027-05-05", "2027-06-16",
  "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-15"
))

# --- CPI release dates (2024-2027) ---
CPI_DATES <- as.Date(c(
  "2024-01-11", "2024-02-13", "2024-03-12", "2024-04-10",
  "2024-05-15", "2024-06-12", "2024-07-11", "2024-08-14",
  "2024-09-11", "2024-10-10", "2024-11-13", "2024-12-11",
  "2025-01-15", "2025-02-12", "2025-03-12", "2025-04-10",
  "2025-05-13", "2025-06-11", "2025-07-15", "2025-08-12",
  "2025-09-10", "2025-10-14", "2025-11-12", "2025-12-10",
  "2026-01-13", "2026-02-11", "2026-03-11", "2026-04-14",
  "2026-05-12", "2026-06-10", "2026-07-14", "2026-08-12",
  "2026-09-15", "2026-10-13", "2026-11-12", "2026-12-10",
  "2027-01-13", "2027-02-10", "2027-03-10", "2027-04-13",
  "2027-05-12", "2027-06-10", "2027-07-13", "2027-08-11",
  "2027-09-14", "2027-10-13", "2027-11-10", "2027-12-10"
))

# --- Data loading ---
load_all_fred_data <- function(data_dir = "data/crypto") {
  macro_data <- list()
  for (series_id in FRED_SERIES) {
    path <- file.path(data_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- nanoparquet::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    } else {
      cat(sprintf("  WARNING: Missing %s at %s\n", series_id, path))
    }
  }
  if (length(macro_data) < 5) {
    stop("Need at least 5 FRED series, found ", length(macro_data))
  }
  return(macro_data)
}

# --- Helper: get latest value for a series at or before a date ---
latest_value <- function(df, target_date) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  # Handle different column name patterns
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  mask <- dates <= target_date & !is.na(vals)
  if (!any(mask)) return(NA_real_)
  vals[max(which(mask))]
}

# --- Helper: get change over lookback observations ---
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

# --- Helper: rolling mean ---
rolling_mean <- function(df, target_date, window) {
  if (is.null(df) || nrow(df) == 0) return(NA_real_)
  colnames(df) <- tolower(colnames(df))
  date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
  val_col <- intersect(c("value"), colnames(df))[1]
  if (is.na(date_col) || is.na(val_col)) return(NA_real_)
  dates <- as.Date(df[[date_col]])
  vals <- as.numeric(df[[val_col]])
  mask <- dates <= target_date & !is.na(vals)
  idx <- which(mask)
  if (length(idx) < window) return(NA_real_)
  mean(vals[tail(idx, window)])
}

# --- Build 32-feature matrix from all 17 FRED series ---
build_feature_matrix_v2 <- function(macro_data) {
  # Merge core 5 daily series on date
  core_series <- list(
    DFF = "fed_funds_rate", DGS10 = "yield_10y", DGS2 = "yield_2y",
    VIXCLS = "vix", DTWEXBGS = "dxy"
  )

  merged <- NULL
  for (series_id in names(core_series)) {
    if (!series_id %in% names(macro_data)) next
    df <- macro_data[[series_id]]
    colnames(df) <- tolower(colnames(df))
    date_col <- intersect(c("timestamp", "date"), colnames(df))[1]
    val_col <- intersect(c("value"), colnames(df))[1]
    if (is.na(date_col) || is.na(val_col)) next
    sub <- data.frame(date = as.Date(df[[date_col]]), value = as.numeric(df[[val_col]]))
    colnames(sub)[2] <- core_series[[series_id]]
    if (is.null(merged)) {
      merged <- sub
    } else {
      merged <- merge(merged, sub, by = "date", all = TRUE)
    }
  }

  if (is.null(merged) || nrow(merged) == 0) {
    stop("Failed to merge core FRED series")
  }

  # Sort and forward-fill
  merged <- merged[order(merged$date), ]
  for (col in colnames(merged)[-1]) {
    vals <- merged[[col]]
    for (i in seq_along(vals)) {
      if (i > 1 && is.na(vals[i])) vals[i] <- vals[i - 1]
    }
    merged[[col]] <- vals
  }
  merged <- merged[complete.cases(merged[, c("fed_funds_rate", "yield_10y", "yield_2y")]), ]
  n <- nrow(merged)

  cat(sprintf("  Core merge: %d rows, %s to %s\n",
              n, format(min(merged$date), "%Y-%m-%d"), format(max(merged$date), "%Y-%m-%d")))

  # --- Original derived features (v1) ---
  merged$yield_curve <- merged$yield_10y - merged$yield_2y
  merged$rate_momentum <- c(rep(NA, 20), diff(merged$fed_funds_rate, lag = 20))
  merged$vix_change_7d <- c(rep(NA, 5), diff(merged$vix, lag = 5))
  merged$vix_level <- ifelse(merged$vix < 15, 0,
                      ifelse(merged$vix < 25, 1,
                      ifelse(merged$vix < 35, 2, 3)))
  merged$dxy_change_30d <- c(rep(NA, 20), diff(merged$dxy, lag = 20))

  # Rate trend: Pearson correlation over 60 obs
  merged$rate_trend_90d <- NA_real_
  for (i in 60:n) {
    vals <- merged$fed_funds_rate[(i - 59):i]
    if (sd(vals) < 1e-10) {
      merged$rate_trend_90d[i] <- 0.0
    } else {
      merged$rate_trend_90d[i] <- cor(seq_len(60), vals)
    }
  }

  # --- Calendar features ---
  merged$days_to_fomc <- NA_real_
  merged$is_fomc_week <- 0.0
  merged$days_to_cpi <- NA_real_
  merged$post_fomc_hours <- 720.0

  for (i in seq_len(n)) {
    d <- merged$date[i]
    future_fomc <- FOMC_DATES[FOMC_DATES >= d]
    merged$days_to_fomc[i] <- if (length(future_fomc) > 0) min(30, as.numeric(min(future_fomc) - d)) else 30
    d_week <- format(d, "%G-%V")
    merged$is_fomc_week[i] <- ifelse(d_week %in% format(FOMC_DATES, "%G-%V"), 1.0, 0.0)
    future_cpi <- CPI_DATES[CPI_DATES >= d]
    merged$days_to_cpi[i] <- if (length(future_cpi) > 0) min(30, as.numeric(min(future_cpi) - d)) else 30
    past_fomc <- FOMC_DATES[FOMC_DATES <= d]
    if (length(past_fomc) > 0) {
      merged$post_fomc_hours[i] <- min(720, as.numeric(difftime(d, max(past_fomc), units = "hours")))
    }
  }

  # Consensus (from historical DFF)
  merged$prior_value <- c(NA, merged$fed_funds_rate[-n])
  merged$surprise_direction <- sign(merged$fed_funds_rate - merged$prior_value)

  # --- NEW: Leading indicators (per-row from non-daily series) ---
  merged$icsa_4wk_avg <- NA_real_
  merged$icsa_change_4w <- NA_real_
  merged$ccsa_level <- NA_real_
  merged$ism_pmi <- NA_real_
  merged$ism_change <- NA_real_
  merged$mfg_employment <- NA_real_
  merged$hy_spread <- NA_real_

  # Compute per-row to handle mixed-frequency data correctly
  cat("  Computing leading indicator features (per-row)...\n")
  for (i in seq_len(n)) {
    d <- merged$date[i]
    merged$icsa_4wk_avg[i] <- rolling_mean(macro_data[["ICSA"]], d, 4)
    merged$icsa_change_4w[i] <- change_value(macro_data[["ICSA"]], d, 4)
    merged$ccsa_level[i] <- latest_value(macro_data[["CCSA"]], d)
    merged$ism_pmi[i] <- latest_value(macro_data[["IPMAN"]], d)
    merged$ism_change[i] <- change_value(macro_data[["IPMAN"]], d, 1)
    merged$mfg_employment[i] <- latest_value(macro_data[["MANEMP"]], d)
    merged$hy_spread[i] <- latest_value(macro_data[["BAMLH0A0HYM2"]], d)
  }

  # --- NEW: Inflation expectations ---
  merged$breakeven_10y <- NA_real_
  merged$breakeven_5y5y <- NA_real_
  merged$breakeven_change_30d <- NA_real_
  merged$real_rate <- NA_real_

  cat("  Computing inflation expectation features...\n")
  for (i in seq_len(n)) {
    d <- merged$date[i]
    be10 <- latest_value(macro_data[["T10YIE"]], d)
    be5y5y <- latest_value(macro_data[["T5YIFR"]], d)
    merged$breakeven_10y[i] <- be10
    merged$breakeven_5y5y[i] <- be5y5y
    merged$breakeven_change_30d[i] <- change_value(macro_data[["T10YIE"]], d, 20)
    if (!is.na(be10) && !is.na(merged$yield_10y[i])) {
      merged$real_rate[i] <- merged$yield_10y[i] - be10
    }
  }

  # --- NEW: Prior actuals ---
  merged$prior_cpi_yoy <- NA_real_
  merged$prior_gdp_qoq <- NA_real_
  merged$prior_payrolls_k <- NA_real_
  merged$prior_unemployment <- NA_real_

  cat("  Computing prior actuals features...\n")
  for (i in seq_len(n)) {
    d <- merged$date[i]
    # CPI YoY from CPIAUCSL
    cpi_now <- latest_value(macro_data[["CPIAUCSL"]], d)
    cpi_change_12m <- change_value(macro_data[["CPIAUCSL"]], d, 12)
    if (!is.na(cpi_now) && !is.na(cpi_change_12m) && cpi_now > 0) {
      cpi_12m_ago <- cpi_now - cpi_change_12m
      if (cpi_12m_ago > 0) {
        merged$prior_cpi_yoy[i] <- (cpi_now / cpi_12m_ago - 1.0) * 100.0
      }
    }
    # GDP QoQ from GDPC1
    gdp_now <- latest_value(macro_data[["GDPC1"]], d)
    gdp_change <- change_value(macro_data[["GDPC1"]], d, 1)
    if (!is.na(gdp_now) && !is.na(gdp_change) && (gdp_now - gdp_change) > 0) {
      merged$prior_gdp_qoq[i] <- (gdp_change / (gdp_now - gdp_change)) * 100.0 * 4.0
    }
    # Payrolls MoM from PAYEMS
    merged$prior_payrolls_k[i] <- change_value(macro_data[["PAYEMS"]], d, 1)
    # Unemployment from UNRATE
    merged$prior_unemployment[i] <- latest_value(macro_data[["UNRATE"]], d)
  }

  # --- Drop rows with too many NAs ---
  feat_cols <- FEATURE_NAMES_V2
  na_counts <- rowSums(is.na(merged[, feat_cols]))
  # Allow up to 5 NAs (will be imputed to 0 after standardization)
  keep_mask <- na_counts <= 5
  merged <- merged[keep_mask, ]
  cat(sprintf("  After dropping rows with >5 NAs: %d rows\n", nrow(merged)))

  # Impute remaining NAs with column medians
  for (col in feat_cols) {
    na_mask <- is.na(merged[[col]])
    if (any(na_mask)) {
      med <- median(merged[[col]], na.rm = TRUE)
      if (is.na(med)) med <- 0.0
      merged[[col]][na_mask] <- med
      cat(sprintf("    Imputed %d NAs in %s with median %.4f\n", sum(na_mask), col, med))
    }
  }

  if (nrow(merged) < 50) {
    stop("Too few rows (", nrow(merged), ") — need at least 50 for training")
  }

  # --- Outcome: change in DFF at next FOMC meeting (continuous) ---
  y <- rep(NA_real_, nrow(merged))
  for (i in seq_len(nrow(merged) - 1)) {
    d <- merged$date[i]
    future_fomc <- FOMC_DATES[FOMC_DATES > d]
    if (length(future_fomc) == 0) next
    next_fomc <- min(future_fomc)
    fomc_idx <- which(merged$date >= next_fomc)
    if (length(fomc_idx) == 0) next
    fomc_row <- fomc_idx[1]
    # Continuous outcome: rate change in basis points
    y[i] <- (merged$fed_funds_rate[fomc_row] - merged$fed_funds_rate[i]) * 100
  }
  merged$y <- y
  merged <- merged[!is.na(merged$y), ]
  cat(sprintf("  After outcome alignment: %d rows\n", nrow(merged)))

  # --- Downsample to weekly ---
  merged$week <- format(merged$date, "%G-%V")
  weekly_idx <- !duplicated(merged$week)
  merged <- merged[weekly_idx, ]
  cat(sprintf("  After weekly downsample: %d rows\n", nrow(merged)))

  # --- Build Stan data ---
  X <- as.matrix(merged[, feat_cols])
  colnames(X) <- feat_cols

  # Standardize
  X_means <- colMeans(X)
  X_sds <- apply(X, 2, sd)
  X_sds[X_sds < 1e-10] <- 1.0
  X_std <- scale(X, center = X_means, scale = X_sds)

  # Also standardize outcome for numerical stability
  y <- merged$y
  y_mean <- mean(y)
  y_sd <- sd(y)
  if (y_sd < 1e-10) y_sd <- 1.0
  y_std <- (y - y_mean) / y_sd

  cat(sprintf("  Feature scale ranges: min_sd=%.4f, max_sd=%.4f\n", min(X_sds), max(X_sds)))
  cat(sprintf("  Outcome: mean=%.4f, sd=%.4f (bps)\n", y_mean, y_sd))

  list(
    X = X_std, y = y_std, N = nrow(merged), P = length(feat_cols), K = 2,
    X_means = X_means, X_sds = X_sds,
    y_mean = y_mean, y_sd = y_sd
  )
}

generate_synthetic_data_v2 <- function(n = 200) {
  set.seed(42)
  P <- length(FEATURE_NAMES_V2)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- FEATURE_NAMES_V2

  regime <- sample(1:2, n, replace = TRUE, prob = c(0.6, 0.4))
  beta1 <- c(0.5, 0.3, -0.2, 0.4, 0.6, rep(0.1, P - 5))
  beta2 <- c(-0.3, -0.2, 0.3, -0.4, -0.5, rep(-0.1, P - 5))

  mu <- ifelse(regime == 1, X %*% beta1 + 0.5, X %*% beta2 - 0.3)
  sigma <- exp(ifelse(regime == 1, 0.3, 0.5))
  y <- rnorm(n, mean = mu, sd = sigma)

  list(X = X, y = as.numeric(y), N = n, P = P, K = 2,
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
fit_distributional_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "regime_switching_distributional.stan")

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  # Only pass Stan-declared data variables (exclude R metadata)
  stan_vars <- list(
    N = stan_data$N, P = stan_data$P, K = stan_data$K,
    X = stan_data$X, y = stan_data$y
  )

  cat("Fitting distributional model (4 chains, 3000 iterations per chain)...\n")
  fit <- model$sample(
    data = stan_vars,
    chains = 4,
    parallel_chains = 4,
    iter_warmup = 1500,
    iter_sampling = 1500,
    refresh = 200,
    seed = 42,
    adapt_delta = 0.97,
    max_treedepth = 14,
    init = 0
  )

  return(fit)
}

# --- Export ---
export_posterior_v3 <- function(fit, output_dir, stan_data) {
  source(file.path(SCRIPT_DIR, "export_posterior_v3.R"))
  export_distributional_posterior(fit, output_dir, FEATURE_NAMES_V2, stan_data)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Economics Bayesian Training V3 (Improved MCMC)\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_synthetic_data_v2(n = 100)
} else {
  cat("Loading all 17 FRED macro series...\n")
  macro_data <- load_all_fred_data()
  cat("Building 15-feature matrix...\n")
  stan_data <- build_feature_matrix_v2(macro_data)
}

cat(sprintf("\nData: N=%d, P=%d, K=%d\n", stan_data$N, stan_data$P, stan_data$K))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_distributional_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
print(fit$diagnostic_summary())

# Export
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
export_posterior_v3(fit, output_dir, stan_data)

cat("\nDone! V3 distributional artifact saved to: ", output_dir, "\n")
