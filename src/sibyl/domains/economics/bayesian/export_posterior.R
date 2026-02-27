#!/usr/bin/env Rscript
# Export Stan posterior draws to JSON artifact for Python inference.
#
# Called by train_economics.R after model fitting.
# Produces posterior.json in the Sibyl BayesianExpert artifact format.

suppressPackageStartupMessages({
  library(posterior)
  library(jsonlite)
})

export_economics_posterior <- function(fit, output_dir, feature_names) {
  # Extract posterior draws
  draws <- fit$draws(format = "draws_matrix")
  n_draws <- nrow(draws)
  n_features <- length(feature_names)
  K <- 2  # Number of regimes

  cat(sprintf("Exporting %d posterior draws for %d regimes, %d features\n",
              n_draws, K, n_features))

  # Extract per-regime coefficients
  regimes <- list()
  for (k in 1:K) {
    regime_data <- list()

    # Intercept
    alpha_name <- sprintf("alpha[%d]", k)
    regime_data[["intercept"]] <- as.numeric(draws[, alpha_name])

    # Feature coefficients
    for (p in 1:n_features) {
      beta_name <- sprintf("beta[%d,%d]", k, p)
      regime_data[[feature_names[p]]] <- as.numeric(draws[, beta_name])
    }

    regimes[[k]] <- regime_data
  }

  # Extract transition matrix (posterior mean)
  trans_matrix <- matrix(0, nrow = K, ncol = K)
  for (i in 1:K) {
    for (j in 1:K) {
      param_name <- sprintf("transition[%d,%d]", i, j)
      trans_matrix[i, j] <- mean(draws[, param_name])
    }
  }

  # Compute diagnostics
  summary_df <- fit$summary()
  rhat_vals <- summary_df$rhat[!is.na(summary_df$rhat)]
  ess_bulk_vals <- summary_df$ess_bulk[!is.na(summary_df$ess_bulk)]

  diagnostics <- list(
    rhat_max = max(rhat_vals),
    rhat_mean = mean(rhat_vals),
    ess_bulk_min = min(ess_bulk_vals),
    ess_bulk_median = median(ess_bulk_vals),
    n_divergent = sum(fit$diagnostic_summary()$num_divergent),
    n_max_treedepth = sum(fit$diagnostic_summary()$num_max_treedepth)
  )

  # Try to compute LOO-ELPD if loo package is available
  tryCatch({
    library(loo)
    loo_result <- fit$loo()
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_p_eff <- loo_result$estimates["p_loo", "Estimate"]
  }, error = function(e) {
    cat("LOO-ELPD computation skipped:", conditionMessage(e), "\n")
  })

  # Build artifact
  artifact <- list(
    model_type = "stan_regime_switching",
    domain = "economics",
    version = 1,
    n_draws = n_draws,
    n_regimes = K,
    regime_names = c("hawkish", "dovish"),
    feature_names = feature_names,
    regimes = regimes,
    transition_matrix = as.list(as.data.frame(trans_matrix)),
    regime_probs = c(0.5, 0.5),
    diagnostics = diagnostics
  )

  # Write JSON
  output_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, output_path, pretty = TRUE, auto_unbox = TRUE)
  cat(sprintf("Posterior artifact saved to: %s\n", output_path))

  # Print diagnostics summary
  cat("\n--- Posterior Diagnostics ---\n")
  cat(sprintf("  Rhat max:        %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:       %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:    %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median: %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  Divergences:     %d\n", diagnostics$n_divergent))
  if (!is.null(diagnostics$loo_elpd)) {
    cat(sprintf("  LOO-ELPD:        %.1f\n", diagnostics$loo_elpd))
  }
}
