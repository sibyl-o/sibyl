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
#   SIBYL_PYTHON=.venv/bin/python Rscript train_economics_cpi.R \
#     --original-releases releases.json --vintage-dir vintages \
#     --fit-before 2025-07-16T00:00:00Z --output models/candidate
#   Rscript train_economics_cpi.R --test  # Smoke test with synthetic data
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite"))
#   cmdstanr::install_cmdstan()

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/economics_cpi_mom_v1/bayesian/per_indicator/cpi"
original_releases_path <- NULL
vintage_dir <- NULL
fit_before <- NULL
test_mode <- FALSE

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--original-releases" && i < length(args)) {
    original_releases_path <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--vintage-dir" && i < length(args)) {
    vintage_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--fit-before" && i < length(args)) {
    fit_before <- args[i + 1]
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

if (!test_mode && (is.null(vintage_dir) || is.null(fit_before))) {
  stop("--vintage-dir and --fit-before are required; current macro caches are not historical inputs")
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

# Historical inputs are materialized by load_cpi_vintage_training below.
# The shared Python extractor validates per-release FRED vintages and original
# BLS targets before R receives a feature matrix.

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
  cat("Loading source-validated, point-vintage CPI inputs...\n")
  stan_data <- load_cpi_vintage_training(original_releases_path, vintage_dir, fit_before)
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
