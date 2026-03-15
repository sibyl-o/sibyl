#!/usr/bin/env Rscript
# Train 2-regime switching Bayesian logistic model for equities domain.
#
# Uses cmdstanr to fit a custom Stan model (equities_sector_regime.stan) on
# macro + sector ETF data. Exports posterior draws as JSON for Python inference.
#
# Usage:
#   Rscript train_equities_bayesian.R --output models/equities_bayesian_v1/bayesian
#   Rscript train_equities_bayesian.R --test  # Smoke test with synthetic data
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
output_dir <- "models/equities_bayesian_v1/bayesian"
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

# --- Feature names (12 macro/sector features) ---
FEATURE_NAMES <- c(
  "vix",                   # VIX level (fear gauge)
  "yield_10y",             # 10-year Treasury
  "yield_2y",              # 2-year Treasury
  "yield_curve",           # 10y - 2y spread
  "credit_spread",         # BAA-AAA corporate spread
  "dollar_index",          # Trade-weighted USD
  "sector_momentum",       # Equal-weight sector ETF momentum
  "sector_dispersion",     # Cross-sector return dispersion
  "market_breadth",        # Advance/decline ratio proxy
  "vix_momentum",          # VIX 20d change
  "credit_momentum",       # Credit spread 20d change
  "yield_curve_momentum"   # Yield curve slope 20d change
)

# --- Sector ETFs for computing sector features ---
SECTOR_ETFS <- c("XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLRE", "XLC", "XLB")

# --- Data loading ---
load_equities_data <- function() {
  # Load FRED macro data from parquet files
  macro_dir <- "data/crypto"  # FRED series stored alongside crypto macro data
  equities_dir <- "data/equities"

  # FRED series needed for macro features
  fred_series <- c("VIXCLS", "DGS10", "DGS2", "DTWEXBGS", "BAMLH0A0HYM2")

  macro_data <- list()
  for (series_id in fred_series) {
    path <- file.path(macro_dir, paste0("macro_", series_id, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      macro_data[[series_id]] <- df
      cat(sprintf("  Loaded %s: %d rows\n", series_id, nrow(df)))
    }
  }

  if (length(macro_data) == 0) {
    stop("No FRED macro data found in ", macro_dir)
  }

  # Load sector ETF prices from equity data store
  sector_data <- list()
  for (etf in SECTOR_ETFS) {
    path <- file.path(equities_dir, "prices", paste0(etf, ".parquet"))
    if (file.exists(path)) {
      df <- arrow::read_parquet(path)
      sector_data[[etf]] <- df
      cat(sprintf("  Loaded sector ETF %s: %d rows\n", etf, nrow(df)))
    }
  }

  cat(sprintf("  Loaded %d/%d FRED series, %d/%d sector ETFs\n",
              length(macro_data), length(fred_series),
              length(sector_data), length(SECTOR_ETFS)))

  list(macro = macro_data, sectors = sector_data)
}

build_feature_matrix <- function(data) {
  macro_data <- data$macro
  sector_data <- data$sectors

  # --- Helper functions ---
  latest_val <- function(df, target_date) {
    if (is.null(df) || nrow(df) == 0) return(NA_real_)
    cn <- tolower(colnames(df))
    colnames(df) <- cn
    date_col <- intersect(c("timestamp", "date"), cn)[1]
    val_col <- intersect(c("value", "close"), cn)[1]
    if (is.na(date_col) || is.na(val_col)) return(NA_real_)
    dates <- as.Date(df[[date_col]])
    vals <- as.numeric(df[[val_col]])
    mask <- dates <= target_date & !is.na(vals)
    if (!any(mask)) return(NA_real_)
    vals[max(which(mask))]
  }

  change_val <- function(df, target_date, lookback) {
    if (is.null(df) || nrow(df) == 0) return(NA_real_)
    cn <- tolower(colnames(df))
    colnames(df) <- cn
    date_col <- intersect(c("timestamp", "date"), cn)[1]
    val_col <- intersect(c("value", "close"), cn)[1]
    if (is.na(date_col) || is.na(val_col)) return(NA_real_)
    dates <- as.Date(df[[date_col]])
    vals <- as.numeric(df[[val_col]])
    mask <- dates <= target_date & !is.na(vals)
    idx <- which(mask)
    if (length(idx) < lookback + 1) return(NA_real_)
    vals[idx[length(idx)]] - vals[idx[length(idx) - lookback]]
  }

  # --- Merge core macro series on date ---
  core_series <- list(
    VIXCLS = "vix", DGS10 = "yield_10y", DGS2 = "yield_2y",
    DTWEXBGS = "dollar_index"
  )

  merged <- NULL
  for (series_id in names(core_series)) {
    if (!series_id %in% names(macro_data)) next
    df <- macro_data[[series_id]]
    colnames(df) <- tolower(colnames(df))
    if ("date" %in% colnames(df) && "value" %in% colnames(df)) {
      df <- df[, c("date", "value")]
    } else if ("timestamp" %in% colnames(df) && "value" %in% colnames(df)) {
      df <- df[, c("timestamp", "value")]
      colnames(df)[1] <- "date"
    } else {
      df <- df[, 1:2]
      colnames(df) <- c("date", "value")
    }
    colnames(df)[2] <- core_series[[series_id]]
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

  # Sort and forward-fill
  merged <- merged[order(merged$date), ]
  for (col in colnames(merged)[-1]) {
    vals <- merged[[col]]
    for (i in seq_along(vals)) {
      if (i > 1 && is.na(vals[i])) vals[i] <- vals[i - 1]
    }
    merged[[col]] <- vals
  }
  merged <- merged[complete.cases(merged[, c("vix", "yield_10y", "yield_2y")]), ]

  cat(sprintf("  Merged macro data: %d rows, %d-%d\n",
              nrow(merged),
              as.integer(format(min(merged$date), "%Y")),
              as.integer(format(max(merged$date), "%Y"))))

  n <- nrow(merged)

  # --- Derived macro features ---
  merged$yield_curve <- merged$yield_10y - merged$yield_2y
  merged$vix_momentum <- c(rep(NA, 20), diff(merged$vix, lag = 20))
  merged$yield_curve_momentum <- c(rep(NA, 20),
                                    diff(merged$yield_curve, lag = 20))

  # --- Credit spread from FRED ---
  merged$credit_spread <- NA_real_
  merged$credit_momentum <- NA_real_
  cat("  Computing credit spread features...\n")
  for (i in seq_len(n)) {
    d <- merged$date[i]
    merged$credit_spread[i] <- latest_val(macro_data[["BAMLH0A0HYM2"]], d)
  }
  # Credit momentum: 20-day change
  for (i in 21:n) {
    if (!is.na(merged$credit_spread[i]) && !is.na(merged$credit_spread[i - 20])) {
      merged$credit_momentum[i] <- merged$credit_spread[i] - merged$credit_spread[i - 20]
    }
  }

  # --- Sector features from ETF prices ---
  merged$sector_momentum <- NA_real_
  merged$sector_dispersion <- NA_real_
  merged$market_breadth <- NA_real_

  if (length(sector_data) >= 3) {
    cat(sprintf("  Computing sector features from %d ETFs...\n", length(sector_data)))
    for (i in 21:n) {
      d <- merged$date[i]

      # Compute 20-day return for each sector ETF
      returns_20d <- c()
      for (etf in names(sector_data)) {
        df <- sector_data[[etf]]
        cn <- tolower(colnames(df))
        colnames(df) <- cn
        date_col <- intersect(c("timestamp", "date"), cn)[1]
        close_col <- intersect(c("close", "adj_close", "adjclose"), cn)[1]
        if (is.na(date_col) || is.na(close_col)) next

        dates <- as.Date(df[[date_col]])
        closes <- as.numeric(df[[close_col]])

        # Current price
        mask_now <- dates <= d & !is.na(closes)
        if (!any(mask_now)) next
        price_now <- closes[max(which(mask_now))]

        # Price 20 days ago
        d_20 <- d - 20
        mask_past <- dates <= d_20 & !is.na(closes)
        if (!any(mask_past)) next
        price_past <- closes[max(which(mask_past))]

        if (price_past > 0) {
          returns_20d <- c(returns_20d, (price_now / price_past - 1.0) * 100.0)
        }
      }

      if (length(returns_20d) >= 3) {
        merged$sector_momentum[i] <- mean(returns_20d)
        merged$sector_dispersion[i] <- sd(returns_20d)
        # Market breadth: fraction of sectors with positive 20d returns
        merged$market_breadth[i] <- mean(returns_20d > 0)
      }
    }
  } else {
    cat("  Warning: fewer than 3 sector ETFs available, using proxy features\n")
    # Fallback: use VIX inverse as momentum proxy, constant dispersion
    merged$sector_momentum <- -merged$vix / 10.0
    merged$sector_dispersion <- abs(merged$vix_momentum) * 0.5
    merged$market_breadth <- ifelse(merged$vix < 20, 0.7, 0.3)
  }

  # --- Drop rows with too many NAs, then impute remainder ---
  feat_cols <- FEATURE_NAMES
  na_counts <- rowSums(is.na(merged[, feat_cols]))
  keep_mask <- na_counts <= 4
  merged <- merged[keep_mask, ]
  cat(sprintf("  After dropping rows with >4 NAs: %d rows\n", nrow(merged)))

  for (col in feat_cols) {
    na_mask <- is.na(merged[[col]])
    if (any(na_mask)) {
      med <- median(merged[[col]], na.rm = TRUE)
      if (is.na(med)) med <- 0.0
      merged[[col]][na_mask] <- med
      cat(sprintf("    Imputed %d NAs in %s with median %.4f\n",
                  sum(na_mask), col, med))
    }
  }
  cat(sprintf("  After imputation: %d rows, %d features\n",
              nrow(merged), length(feat_cols)))

  if (nrow(merged) < 50) {
    stop("Too few complete rows (", nrow(merged), ") — need at least 50 for training")
  }

  # --- Outcome: 1 if S&P 500 had positive 20-day forward return ---
  # Uses SPY ETF data if available; falls back to VIX inverse proxy.
  # NOTE: Forward VIX leaks future information — SPY returns are the correct target.
  spy_path <- file.path("data/equities/prices", "SPY.parquet")
  if (file.exists(spy_path)) {
    cat("  Using SPY forward return as target (no VIX leakage)\n")
    spy_df <- arrow::read_parquet(spy_path)
    colnames(spy_df) <- tolower(colnames(spy_df))
    spy_date_col <- intersect(c("timestamp", "date"), colnames(spy_df))[1]
    spy_close_col <- intersect(c("close", "adj_close", "adjclose"), colnames(spy_df))[1]
    spy_dates <- as.Date(spy_df[[spy_date_col]])
    spy_closes <- as.numeric(spy_df[[spy_close_col]])

    y <- rep(NA_real_, nrow(merged))
    for (i in seq_len(nrow(merged))) {
      d <- merged$date[i]
      d_fwd <- d + 20
      # Current SPY price
      mask_now <- spy_dates <= d & !is.na(spy_closes)
      mask_fwd <- spy_dates <= d_fwd & !is.na(spy_closes)
      if (!any(mask_now) || !any(mask_fwd)) next
      price_now <- spy_closes[max(which(mask_now))]
      price_fwd <- spy_closes[max(which(mask_fwd))]
      # Only use if the forward date is actually ~20 days ahead
      if (as.numeric(spy_dates[max(which(mask_fwd))] - d) >= 14 && price_now > 0) {
        y[i] <- ifelse(price_fwd > price_now, 1, 0)
      }
    }
  } else {
    cat("  WARNING: SPY data not found, falling back to VIX inverse proxy\n")
    cat("  This is a leaky proxy — run scripts/ingest_alpaca_prices.py for SPY data\n")
    y <- rep(NA_real_, nrow(merged))
    for (i in seq_len(nrow(merged) - 20)) {
      if (!is.na(merged$vix[i + 20]) && !is.na(merged$vix[i])) {
        y[i] <- ifelse(merged$vix[i + 20] < merged$vix[i], 1, 0)
      }
    }
  }
  merged$y <- y
  merged <- merged[!is.na(merged$y), ]
  cat(sprintf("  After outcome alignment: %d rows\n", nrow(merged)))

  # --- Downsample to weekly frequency ---
  merged$week <- format(merged$date, "%G-%V")
  weekly_idx <- !duplicated(merged$week)
  merged <- merged[weekly_idx, ]
  cat(sprintf("  After weekly downsample: %d rows\n", nrow(merged)))

  # --- Build Stan data ---
  X <- as.matrix(merged[, feat_cols])
  colnames(X) <- feat_cols

  # Standardize features for MCMC stability
  X_means <- colMeans(X)
  X_sds <- apply(X, 2, sd)
  X_sds[X_sds < 1e-10] <- 1.0
  X_std <- scale(X, center = X_means, scale = X_sds)

  cat(sprintf("  Feature scale ranges: min_sd=%.4f, max_sd=%.4f\n",
              min(X_sds), max(X_sds)))

  list(X = X_std, y = merged$y, N = nrow(merged), P = length(feat_cols), K = 2,
       X_means = X_means, X_sds = X_sds)
}

generate_synthetic_data <- function(n = 200) {
  set.seed(42)
  P <- length(FEATURE_NAMES)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- FEATURE_NAMES

  # Two regimes: risk_on and risk_off
  regime <- sample(1:2, n, replace = TRUE, prob = c(0.6, 0.4))

  beta1 <- c(-0.3, 0.2, 0.1, 0.4, -0.5, -0.1, 0.6, -0.3, 0.5, -0.2, -0.3, 0.3)
  beta2 <- c(0.5, -0.1, -0.2, -0.3, 0.4, 0.2, -0.4, 0.3, -0.3, 0.4, 0.5, -0.2)

  eta <- ifelse(
    regime == 1,
    X %*% beta1 + 0.5,
    X %*% beta2 - 0.3
  )
  y <- rbinom(n, 1, plogis(eta))

  list(X = X, y = y, N = n, P = P, K = 2,
       X_means = NULL, X_sds = NULL)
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
    normalizePath("src/sibyl/domains/equities/bayesian")
  }
})

# --- Model fitting ---
fit_model <- function(stan_data) {
  stan_file <- file.path(SCRIPT_DIR, "equities_sector_regime.stan")

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  stan_vars <- list(
    N = stan_data$N, P = stan_data$P, K = stan_data$K,
    X = stan_data$X, y = stan_data$y
  )

  cat("Fitting model (4 chains, 2000 iterations)...\n")
  fit <- model$sample(
    data = stan_vars,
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
  export_equities_posterior(fit, output_dir, FEATURE_NAMES, stan_data)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl Equities Bayesian Training\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  stan_data <- generate_synthetic_data(n = 100)
} else {
  cat("Loading macro + sector ETF data...\n")
  data <- load_equities_data()
  cat("Building feature matrix...\n")
  stan_data <- build_feature_matrix(data)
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
