#!/usr/bin/env Rscript
# export_posterior.R -- Export brms posterior draws to JSON for Python inference
#
# Exports posterior.json in the Sibyl BayesianExpert artifact format:
#   - fixed_effects: {intercept: [...], feature1: [...], ...}
#   - random_effects: {} (empty -- crypto has no group-level effects)
#   - diagnostics: {max_rhat, min_ess_bulk, loo_elpd, loo_se}
#   - scaling: {feature1_mean, feature1_sd, ...}
#
# The Python BayesianExpert uses un-standardized feature names, so we export
# coefficients on the standardized scale plus scaling parameters. The Python
# side standardizes inputs at inference time using the exported scaling params.
#
# Called by train_crypto.R after model fitting.
#
# Usage:
#   source("export_posterior.R")
#   export_crypto_posterior(fit, "models/crypto_v13/bayesian", feature_names, scaling)

suppressPackageStartupMessages({
  library(jsonlite)
})

export_crypto_posterior <- function(fit, output_dir, feature_names, scaling = NULL) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

  # -- Extract posterior draws -------------------------------------------------

  # Fixed effects draws: matrix (n_draws x n_params)
  fixed_draws <- as.matrix(fit, variable = "^b_", regex = TRUE)
  n_draws <- nrow(fixed_draws)

  cat(sprintf("Extracting %d posterior draws\n", n_draws))

  # Map brms parameter names to clean feature names
  # brms names: b_Intercept, b_log_return_1d_z, b_volatility_30d_z, ...
  param_names <- colnames(fixed_draws)
  cat("Fixed effect parameters:", length(param_names), "total\n")

  # Intercept
  intercept_col <- grep("Intercept", param_names, value = TRUE)
  intercept_draws <- as.numeric(fixed_draws[, intercept_col])

  # Feature coefficients (order matches Python feature_names)
  fixed_effects <- list(intercept = intercept_draws)

  for (fname in feature_names) {
    brms_name <- paste0("b_", fname, "_z")
    if (brms_name %in% param_names) {
      fixed_effects[[fname]] <- as.numeric(fixed_draws[, brms_name])
    } else {
      cat(sprintf("WARNING: %s not found in draws, using zeros\n", brms_name))
      fixed_effects[[fname]] <- rep(0, n_draws)
    }
  }

  # -- Diagnostics -------------------------------------------------------------

  rhat_vals <- rhat(fit)
  neff_vals <- neff_ratio(fit)

  diagnostics <- list(
    max_rhat      = max(rhat_vals, na.rm = TRUE),
    min_ess_ratio = min(neff_vals, na.rm = TRUE),
    n_draws       = n_draws,
    n_chains      = fit$fit@sim$chains
  )

  # LOO-ELPD
  tryCatch({
    loo_result <- loo(fit)
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_se   <- loo_result$estimates["elpd_loo", "SE"]
  }, error = function(e) {
    cat("LOO computation failed:", conditionMessage(e), "\n")
  })

  # -- Build artifact ----------------------------------------------------------

  artifact <- list(
    model_type     = "brms_logistic",
    domain         = "crypto",
    version        = 1,
    n_draws        = n_draws,
    feature_names  = feature_names,
    fixed_effects  = fixed_effects,
    random_effects = list(),  # No random effects for crypto
    diagnostics    = diagnostics
  )

  # Include scaling params if provided (for inference-time standardization)
  if (!is.null(scaling)) {
    artifact$scaling <- scaling
  }

  # -- Write JSON --------------------------------------------------------------

  json_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, json_path, auto_unbox = TRUE, digits = 8, pretty = TRUE)

  cat(sprintf("Posterior artifact saved to %s\n", json_path))
  cat(sprintf("  Fixed effects: %d features x %d draws\n",
      length(feature_names), n_draws))
  cat(sprintf("  Random effects: none (crypto has no group-level effects)\n"))

  # Summary of coefficient posterior means
  cat("\n--- Coefficient Posterior Means (top 10 by |mean|) ---\n")
  coef_means <- sapply(feature_names, function(f) mean(fixed_effects[[f]]))
  names(coef_means) <- feature_names
  top_coefs <- sort(abs(coef_means), decreasing = TRUE)[1:min(10, length(coef_means))]
  for (fname in names(top_coefs)) {
    cat(sprintf("  %-30s  %.4f\n", fname, coef_means[fname]))
  }

  invisible(artifact)
}
