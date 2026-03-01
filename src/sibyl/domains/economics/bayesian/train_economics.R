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

build_feature_matrix <- function(macro_data) {
  # Build 17-feature matrix matching Python EconomicsFeatureExtractor.
  # Merges 5 FRED series on date, computes derived features, creates
  # binary outcome (1 = fed funds rate increased at next FOMC meeting).

  # --- Merge 5 FRED series on date ---
  series_map <- list(
    DFF = "fed_funds_rate",
    DGS10 = "yield_10y",
    DGS2 = "yield_2y",
    VIXCLS = "vix",
    DTWEXBGS = "dxy"
  )

  merged <- NULL
  for (series_id in names(series_map)) {
    if (!series_id %in% names(macro_data)) next
    df <- macro_data[[series_id]]
    # Standardise column names: expect date + value columns
    colnames(df) <- tolower(colnames(df))
    if ("date" %in% colnames(df) && "value" %in% colnames(df)) {
      df <- df[, c("date", "value")]
    } else {
      # Fallback: first col is date, second is value
      df <- df[, 1:2]
      colnames(df) <- c("date", "value")
    }
    colnames(df)[2] <- series_map[[series_id]]
    df$date <- as.Date(df$date)
    if (is.null(merged)) {
      merged <- df
    } else {
      merged <- merge(merged, df, by = "date", all = TRUE)
    }
  }

  if (is.null(merged) || nrow(merged) == 0) {
    stop("Failed to merge FRED series — no overlapping dates")
  }

  # Sort by date, forward-fill NAs (FRED series have different trading days)
  merged <- merged[order(merged$date), ]
  for (col in colnames(merged)[-1]) {
    vals <- merged[[col]]
    for (i in seq_along(vals)) {
      if (i > 1 && is.na(vals[i])) vals[i] <- vals[i - 1]
    }
    merged[[col]] <- vals
  }
  merged <- merged[complete.cases(merged), ]

  cat(sprintf("  Merged FRED data: %d rows, %d-%d\n",
              nrow(merged),
              as.integer(format(min(merged$date), "%Y")),
              as.integer(format(max(merged$date), "%Y"))))

  # --- Derived features ---
  n <- nrow(merged)

  # yield_curve = yield_10y - yield_2y
  merged$yield_curve <- merged$yield_10y - merged$yield_2y

  # rate_momentum = current DFF - DFF 20 obs ago (approx 30 biz days)
  merged$rate_momentum <- c(rep(NA, 20), diff(merged$fed_funds_rate, lag = 20))

  # vix_change_7d = current VIX - VIX 5 obs ago (approx 7 trading days)
  merged$vix_change_7d <- c(rep(NA, 5), diff(merged$vix, lag = 5))

  # vix_level: 0=<15, 1=15-25, 2=25-35, 3=>35
  merged$vix_level <- ifelse(merged$vix < 15, 0,
                      ifelse(merged$vix < 25, 1,
                      ifelse(merged$vix < 35, 2, 3)))

  # dxy_change_30d = current DXY - DXY 20 obs ago
  merged$dxy_change_30d <- c(rep(NA, 20), diff(merged$dxy, lag = 20))

  # rate_trend_90d: Pearson correlation over last 60 obs
  merged$rate_trend_90d <- NA_real_
  for (i in 60:n) {
    vals <- merged$fed_funds_rate[(i - 59):i]
    if (sd(vals) < 1e-10) {
      merged$rate_trend_90d[i] <- 0.0
    } else {
      merged$rate_trend_90d[i] <- cor(seq_len(60), vals)
    }
  }

  # --- FOMC / CPI calendar features ---
  # Hardcoded dates matching Python calendar.py (2024-2027)
  fomc_dates <- as.Date(c(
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

  cpi_dates <- as.Date(c(
    # 2024
    "2024-01-11", "2024-02-13", "2024-03-12", "2024-04-10",
    "2024-05-15", "2024-06-12", "2024-07-11", "2024-08-14",
    "2024-09-11", "2024-10-10", "2024-11-13", "2024-12-11",
    # 2025
    "2025-01-15", "2025-02-12", "2025-03-12", "2025-04-10",
    "2025-05-13", "2025-06-11", "2025-07-15", "2025-08-12",
    "2025-09-10", "2025-10-14", "2025-11-12", "2025-12-10",
    # 2026
    "2026-01-13", "2026-02-11", "2026-03-11", "2026-04-14",
    "2026-05-12", "2026-06-10", "2026-07-14", "2026-08-12",
    "2026-09-15", "2026-10-13", "2026-11-12", "2026-12-10",
    # 2027
    "2027-01-13", "2027-02-10", "2027-03-10", "2027-04-13",
    "2027-05-12", "2027-06-10", "2027-07-13", "2027-08-11",
    "2027-09-14", "2027-10-13", "2027-11-10", "2027-12-10"
  ))

  merged$days_to_fomc <- NA_real_
  merged$is_fomc_week <- 0.0
  merged$days_to_cpi <- NA_real_
  merged$post_fomc_hours <- 720.0  # default cap

  for (i in seq_len(n)) {
    d <- merged$date[i]

    # days_to_fomc (capped at 30)
    future_fomc <- fomc_dates[fomc_dates >= d]
    if (length(future_fomc) > 0) {
      merged$days_to_fomc[i] <- min(30, as.numeric(min(future_fomc) - d))
    } else {
      merged$days_to_fomc[i] <- 30
    }

    # is_fomc_week: same ISO week as any FOMC date
    d_week <- format(d, "%G-%V")
    fomc_weeks <- format(fomc_dates, "%G-%V")
    merged$is_fomc_week[i] <- ifelse(d_week %in% fomc_weeks, 1.0, 0.0)

    # days_to_cpi (capped at 30)
    future_cpi <- cpi_dates[cpi_dates >= d]
    if (length(future_cpi) > 0) {
      merged$days_to_cpi[i] <- min(30, as.numeric(min(future_cpi) - d))
    } else {
      merged$days_to_cpi[i] <- 30
    }

    # post_fomc_hours (capped at 720)
    past_fomc <- fomc_dates[fomc_dates <= d]
    if (length(past_fomc) > 0) {
      hours <- as.numeric(difftime(d, max(past_fomc), units = "hours"))
      merged$post_fomc_hours[i] <- min(720, hours)
    }
  }

  # --- Consensus features ---
  # prior_value = lagged fed_funds_rate (1 obs lag)
  merged$prior_value <- c(NA, merged$fed_funds_rate[-n])

  # surprise_direction = sign(current - prior) fed funds rate change
  merged$surprise_direction <- sign(merged$fed_funds_rate - merged$prior_value)

  # --- Drop rows with NAs from lookback features ---
  feat_cols <- FEATURE_NAMES
  complete_mask <- complete.cases(merged[, feat_cols])
  merged <- merged[complete_mask, ]
  cat(sprintf("  After dropping incomplete rows: %d rows\n", nrow(merged)))

  if (nrow(merged) < 50) {
    stop("Too few complete rows (", nrow(merged), ") — need at least 50 for training")
  }

  # --- Outcome: 1 if fed funds rate increased at next FOMC meeting ---
  # For each row, find the next FOMC date and check if DFF rose
  y <- rep(NA_real_, nrow(merged))
  for (i in seq_len(nrow(merged) - 1)) {
    d <- merged$date[i]
    future_fomc <- fomc_dates[fomc_dates > d]
    if (length(future_fomc) == 0) next
    next_fomc <- min(future_fomc)
    # Find the row closest to (but not before) the next FOMC date
    fomc_idx <- which(merged$date >= next_fomc)
    if (length(fomc_idx) == 0) next
    fomc_row <- fomc_idx[1]
    # Rate increased at FOMC?
    y[i] <- ifelse(merged$fed_funds_rate[fomc_row] > merged$fed_funds_rate[i], 1, 0)
  }
  merged$y <- y
  merged <- merged[!is.na(merged$y), ]
  cat(sprintf("  After outcome alignment: %d rows\n", nrow(merged)))

  # --- Downsample to weekly frequency ---
  # Daily data has extreme autocorrelation (adjacent days nearly identical features
  # and identical outcomes), causing HMM regime assignments to have many near-
  # equivalent modes. Weekly subsampling removes this degeneracy.
  merged$week <- format(merged$date, "%G-%V")
  weekly_idx <- !duplicated(merged$week)  # First trading day of each week
  merged <- merged[weekly_idx, ]
  cat(sprintf("  After weekly downsample: %d rows\n", nrow(merged)))

  # --- Build Stan data ---
  X <- as.matrix(merged[, feat_cols])
  colnames(X) <- feat_cols

  # Standardize features for MCMC stability
  X_means <- colMeans(X)
  X_sds <- apply(X, 2, sd)
  X_sds[X_sds < 1e-10] <- 1.0  # Avoid division by zero for constant features
  X_std <- scale(X, center = X_means, scale = X_sds)

  cat(sprintf("  Feature scale ranges: min_sd=%.4f, max_sd=%.4f\n",
              min(X_sds), max(X_sds)))

  list(X = X_std, y = merged$y, N = nrow(merged), P = length(feat_cols), K = 2,
       X_means = X_means, X_sds = X_sds)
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

  list(X = X, y = y, N = n, P = P, K = 2,
       X_means = NULL, X_sds = NULL)  # Synthetic data: no standardization
}

# --- Resolve script directory (robust for Rscript and source()) ---
SCRIPT_DIR <- tryCatch({
  dirname(normalizePath(sys.frame(1)$ofile))
}, error = function(e) {
  # Fallback: commandArgs parsing for Rscript invocation
  args <- commandArgs(trailingOnly = FALSE)
  file_arg <- grep("^--file=", args, value = TRUE)
  if (length(file_arg) > 0) {
    dirname(normalizePath(sub("^--file=", "", file_arg[1])))
  } else {
    # Last resort: known relative path from project root
    normalizePath("src/sibyl/domains/economics/bayesian")
  }
})

# --- Model fitting ---
fit_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "regime_switching.stan")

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
export_posterior <- function(fit, output_dir, stan_data) {
  source(file.path(SCRIPT_DIR, "export_posterior.R"))
  export_economics_posterior(fit, output_dir, FEATURE_NAMES, stan_data)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Economics Bayesian Training\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_synthetic_data(n = 100)
} else {
  cat("Loading FRED macro data...\n")
  macro_data <- load_economics_data()
  cat("Building feature matrix...\n")
  stan_data <- build_feature_matrix(macro_data)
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
export_posterior(fit, output_dir, stan_data)

cat("\nDone! Artifact saved to: ", output_dir, "\n")
