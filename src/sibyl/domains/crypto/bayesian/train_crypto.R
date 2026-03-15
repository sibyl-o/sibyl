#!/usr/bin/env Rscript
# train_crypto.R -- Train crypto Bayesian logistic model via brms
#
# Model: outcome ~ brms logistic on Boruta-selected feature subset
# Data:  parquet files in data/crypto/ (BTC_1d.parquet, etc.)
# Output: posterior draws exported via export_posterior.R
#
# Unlike sports models (NFL, MLB), crypto has NO random effects --
# no "teams" or group-level entities. This is a standard Bayesian
# logistic regression focused on posterior uncertainty quantification
# for Kelly sizing confidence scaling.
#
# Features come from the Boruta-selected subset (typically ~30-35 features
# from the full 129-feature extractor). The model trains on the same
# binary outcome as XGBoost: whether a crypto price contract settles YES.
#
# Requirements:
#   install.packages(c("brms", "arrow", "cmdstanr", "jsonlite"))
#   cmdstanr::install_cmdstan()
#
# Usage:
#   Rscript train_crypto.R [output_dir] [--test]
#   Rscript train_crypto.R models/crypto_v13/bayesian
#   Rscript train_crypto.R models/crypto_v13/bayesian --test

suppressPackageStartupMessages({
  library(brms)
  library(arrow)
  library(jsonlite)
})

# -- Configuration -------------------------------------------------------------

args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/crypto_bayesian_v1/bayesian"
test_mode <- FALSE

for (i in seq_along(args)) {
  if (args[i] == "--test") {
    test_mode <- TRUE
  } else if (!startsWith(args[i], "--")) {
    output_dir <- args[i]
  }
}

dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

cat("=" |> strrep(60), "\n")
cat("Sibyl Crypto Bayesian Training\n")
cat("=" |> strrep(60), "\n\n")
cat("Output directory:", output_dir, "\n")
cat("Test mode:", test_mode, "\n\n")

# -- Data Loading --------------------------------------------------------------
# Load training data from parquet files. The trainer exports a feature matrix
# with the Boruta-selected features + binary outcome column.

load_crypto_data <- function() {
  # Look for pre-built training matrix from the XGBoost trainer
  # The crypto trainer saves features.json listing the Boruta-selected names
  model_dir <- dirname(output_dir)
  features_path <- file.path(model_dir, "features.json")

  if (!file.exists(features_path)) {
    stop(
      "features.json not found at ", features_path, "\n",
      "Train the XGBoost model first to generate the Boruta-selected feature list."
    )
  }

  feature_names <- fromJSON(features_path)
  cat(sprintf("Boruta-selected features: %d\n", length(feature_names)))

  # Load BTC daily data for feature extraction
  btc_path <- "data/crypto/BTC_1d.parquet"
  if (!file.exists(btc_path)) {
    stop("BTC_1d.parquet not found at ", btc_path)
  }

  btc <- read_parquet(btc_path)
  cat(sprintf("Loaded BTC_1d: %d rows\n", nrow(btc)))

  list(
    btc = btc,
    feature_names = feature_names
  )
}

generate_synthetic_data <- function(n = 500) {
  # Generate synthetic data for pipeline testing
  set.seed(42)

  # Use a representative crypto feature set (subset of the 129 features)
  feature_names <- c(
    "log_return_1d", "volatility_30d", "rsi_14", "macd_signal",
    "volume_ratio_20d", "bb_position", "atr_pct", "obv_slope",
    "funding_rate", "oi_change_pct", "fear_greed_idx",
    "btc_dominance", "dxy_change", "vix_level", "yield_curve",
    "hash_rate_change", "active_addresses_change",
    "realized_vol_5d", "realized_vol_20d", "jump_indicator",
    "amihud_illiquidity", "roll_spread",
    "seasonality_hour_sin", "seasonality_hour_cos",
    "fomc_days_until", "news_sentiment_score"
  )

  P <- length(feature_names)
  X <- matrix(rnorm(n * P), nrow = n, ncol = P)
  colnames(X) <- feature_names

  # Generate binary outcome with logistic link
  true_beta <- runif(P, -0.5, 0.5)
  eta <- X %*% true_beta + rnorm(n, 0, 0.3)
  outcome <- rbinom(n, 1, plogis(eta))

  df <- as.data.frame(X)
  df$outcome <- outcome

  list(df = df, feature_names = feature_names)
}

# -- Model Fitting -------------------------------------------------------------

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  data <- generate_synthetic_data(n = 200)
  df <- data$df
  feature_names <- data$feature_names
} else {
  # Try exported parquet first (from scripts/export_crypto_bayesian_data.py)
  bayesian_parquet <- "data/crypto/bayesian_training.parquet"
  if (file.exists(bayesian_parquet)) {
    cat(sprintf("Loading exported training data: %s\n", bayesian_parquet))
    df <- read_parquet(bayesian_parquet)
    feature_names <- setdiff(colnames(df), "outcome")
    cat(sprintf("Loaded %d rows, %d features from parquet\n",
                nrow(df), length(feature_names)))
  } else {
    # Fall back to features.json + BTC parquet (original path)
    cat("Loading crypto training data...\n")
    data <- load_crypto_data()
    # load_crypto_data returns raw BTC prices + feature names but cannot
    # extract features itself. Export parquet first:
    #   python scripts/export_crypto_bayesian_data.py --model-dir models/crypto_v11
    stop(
      "Pre-exported training data not found at ", bayesian_parquet, "\n",
      "Run: python scripts/export_crypto_bayesian_data.py --model-dir <model_dir>"
    )
  }
}

cat(sprintf("Training data: %d rows, %d features\n", nrow(df), length(feature_names)))

# Standardize features for better MCMC sampling
scaling <- list()
for (fname in feature_names) {
  m <- mean(df[[fname]], na.rm = TRUE)
  s <- sd(df[[fname]], na.rm = TRUE)
  if (s == 0) s <- 1  # avoid division by zero for constant features
  scaling[[paste0(fname, "_mean")]] <- m
  scaling[[paste0(fname, "_sd")]] <- s
  df[[paste0(fname, "_z")]] <- (df[[fname]] - m) / s
}

# Build formula: outcome ~ feature1_z + feature2_z + ...
z_names <- paste0(feature_names, "_z")
formula_str <- paste("outcome ~", paste(z_names, collapse = " + "))
bf_formula <- bf(as.formula(formula_str))

cat("\nModel formula:\n")
cat("  outcome ~", paste(feature_names[1:3], collapse = " + "), "+ ... (",
    length(feature_names), "features)\n\n")

# Fit brms model -- no random effects (crypto has no groups)
# Priors:
#   - Intercept: N(0, 2) -- weak, centered near 50/50
#   - Fixed slopes: N(0, 1) -- moderate regularization (prevents overfitting)
#   - horseshoe(3) could be used for sparse selection but we already have
#     Boruta pre-selection so standard normal priors suffice
cat("Fitting brms model...\n")

n_chains <- if (test_mode) 2 else 4
n_iter <- if (test_mode) 1000 else 4000
n_warmup <- if (test_mode) 500 else 1000

fit <- brm(
  bf_formula,
  data    = df,
  family  = bernoulli(link = "logit"),
  prior   = c(
    prior(normal(0, 2), class = "Intercept"),
    prior(normal(0, 1), class = "b")
  ),
  iter    = n_iter,
  warmup  = n_warmup,
  chains  = n_chains,
  cores   = n_chains,
  seed    = 42,
  backend = "cmdstanr",
  silent  = 2,
  control = list(adapt_delta = 0.95, max_treedepth = 12)
)

cat("Model fitted.\n\n")

# -- Diagnostics ---------------------------------------------------------------

cat("=== Model Summary ===\n")
print(summary(fit))

rhat_vals <- rhat(fit)
max_rhat <- max(rhat_vals, na.rm = TRUE)
cat(sprintf("\nMax Rhat: %.4f (should be < 1.01)\n", max_rhat))

if (max_rhat > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max_rhat, 4),
             "— not saving model artifact"))
}

# Save model to disk (only after convergence check passes)
saveRDS(fit, file.path(output_dir, "brms_crypto_bias.rds"))
cat(sprintf("Model saved to %s\n\n", file.path(output_dir, "brms_crypto_bias.rds")))

tryCatch({
  loo_result <- loo(fit)
  cat(sprintf("LOO-ELPD: %.2f (SE: %.2f)\n",
      loo_result$estimates["elpd_loo", "Estimate"],
      loo_result$estimates["elpd_loo", "SE"]))
}, error = function(e) {
  cat("LOO computation failed:", conditionMessage(e), "\n")
})

# -- Export Posterior -----------------------------------------------------------

cat("\nExporting posterior draws...\n")
# Try multiple paths to find export_posterior.R
export_script <- "src/sibyl/domains/crypto/bayesian/export_posterior.R"
if (!file.exists(export_script)) {
  # Fallback: same directory as this script
  this_dir <- tryCatch(
    dirname(sys.frame(1)$ofile),
    error = function(e) {
      f <- grep("--file=", commandArgs(trailingOnly = FALSE), value = TRUE)
      if (length(f) > 0) dirname(sub("^--file=", "", f[1])) else "."
    }
  )
  export_script <- file.path(this_dir, "export_posterior.R")
}
source(export_script)
export_crypto_posterior(fit, output_dir, feature_names, scaling)

cat("\nDone. Artifacts saved to:", output_dir, "\n")
