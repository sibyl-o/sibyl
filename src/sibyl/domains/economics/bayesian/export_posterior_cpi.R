#!/usr/bin/env Rscript
# Export single-regime CPI Stan posterior to JSON artifact for Python inference.
#
# Key difference from export_posterior_v3.R:
#   - K=1 Stan model (no transition matrix, scalar alpha_mu / log_sigma)
#   - Pads output to K=2 format for EconomicsBayesianExpert compatibility:
#     regime[2] = duplicate of regime[1], regime_probs = [1.0, 0.0]
#     identity transition matrix [[1,0],[0,1]]
#   - This lets the existing Python loader work unchanged.
#
# Called by train_economics_cpi.R after model fitting.
# Produces posterior.json in the same format as v3 but with single-regime data.

suppressPackageStartupMessages({
  library(posterior)
  library(jsonlite)
})

export_single_regime_posterior <- function(fit, output_dir, feature_names, stan_data = NULL) {
  draws <- fit$draws(format = "draws_matrix")
  n_draws <- nrow(draws)
  n_features <- length(feature_names)

  cat(sprintf("Exporting %d posterior draws for 1 regime (CPI), %d features (distributional)\n",
              n_draws, n_features))

  has_std <- !is.null(stan_data) && !is.null(stan_data$X_means) && !is.null(stan_data$X_sds)
  has_y_std <- !is.null(stan_data) && !is.null(stan_data$y_mean) && !is.null(stan_data$y_sd)

  if (has_std) {
    cat("  Un-standardizing coefficients for raw-scale Python inference\n")
    X_means <- stan_data$X_means
    X_sds <- stan_data$X_sds
  }
  if (has_y_std) {
    cat(sprintf("  Outcome un-standardization: y_mean=%.4f, y_sd=%.4f\n",
                stan_data$y_mean, stan_data$y_sd))
    y_mean <- stan_data$y_mean
    y_sd <- stan_data$y_sd
  }

  # --- Extract single-regime parameters ---
  # Stan model has scalar alpha_mu, vector beta_mu[P], scalar log_sigma
  alpha_mu_draws <- as.numeric(draws[, "alpha_mu"])

  beta_mu_draws <- matrix(0, nrow = n_draws, ncol = n_features)
  for (p in 1:n_features) {
    beta_mu_name <- sprintf("beta_mu[%d]", p)
    beta_mu_draws[, p] <- as.numeric(draws[, beta_mu_name])
  }

  log_sigma_draws <- as.numeric(draws[, "log_sigma"])

  # --- Un-standardize mu coefficients ---
  if (has_std) {
    for (d in 1:n_draws) {
      alpha_mu_draws[d] <- alpha_mu_draws[d] - sum(beta_mu_draws[d, ] * X_means / X_sds)
      beta_mu_draws[d, ] <- beta_mu_draws[d, ] / X_sds
    }
  }

  # Un-standardize outcome scale: mu_raw = mu_std * y_sd + y_mean
  if (has_y_std) {
    for (d in 1:n_draws) {
      alpha_mu_draws[d] <- alpha_mu_draws[d] * y_sd + y_mean
      beta_mu_draws[d, ] <- beta_mu_draws[d, ] * y_sd
    }
  }

  # Adjust sigma for outcome scale: sigma_raw = exp(log_sigma_std) * y_sd
  if (has_y_std) {
    log_sigma_draws <- log_sigma_draws + log(y_sd)
  }

  # --- Build single regime data ---
  regime_mu <- list()
  regime_mu[["intercept"]] <- alpha_mu_draws
  for (p in 1:n_features) {
    regime_mu[[feature_names[p]]] <- beta_mu_draws[, p]
  }

  sigma_data <- list(intercept = log_sigma_draws)

  # --- Pad to K=2 format for Python loader compatibility ---
  # Regime 0 = actual CPI model, regime 1 = duplicate (weight 0.0)
  regimes <- list(regime_mu, regime_mu)
  sigma_regimes <- list(sigma_data, sigma_data)

  # --- Diagnostics ---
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

  tryCatch({
    library(loo)
    loo_result <- fit$loo()
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_p_eff <- loo_result$estimates["p_loo", "Estimate"]
  }, error = function(e) {
    cat("LOO-ELPD computation skipped:", conditionMessage(e), "\n")
  })

  # --- Build artifact ---
  artifact <- list(
    model_type = "stan_single_regime_cpi",
    domain = "economics",
    indicator = "CPI",
    version = 4,
    target_contract = stan_data$target_contract,
    training_provenance = stan_data$training_provenance,
    training_release_hashes = stan_data$training_release_hashes,
    feature_vintage = stan_data$feature_vintage,
    trained_through = stan_data$trained_through,
    fit_before = stan_data$fit_before,
    training_input_sha256 = stan_data$training_input_sha256,
    is_distributional = TRUE,
    sigma_constant = TRUE,
    n_draws = n_draws,
    n_regimes = 2,  # Padded for loader compatibility (real K=1)
    n_regimes_actual = 1,
    regime_names = c("cpi_model", "cpi_model_dup"),
    feature_names = feature_names,
    regimes = regimes,
    sigma_regimes = sigma_regimes,
    # Identity transition + all weight on regime 0
    transition_matrix = list(c(1.0, 0.0), c(0.0, 1.0)),
    regime_probs = c(1.0, 0.0),
    diagnostics = diagnostics
  )

  output_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, output_path, pretty = TRUE, auto_unbox = TRUE)
  cat(sprintf("CPI single-regime posterior artifact saved to: %s\n", output_path))

  # Print diagnostics
  cat("\n--- Posterior Diagnostics (CPI) ---\n")
  cat(sprintf("  Rhat max:        %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:       %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:    %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median: %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  Divergences:     %d\n", diagnostics$n_divergent))
  cat(sprintf("  Sigma (mean exp): %.4f\n", mean(exp(log_sigma_draws))))
  cat(sprintf("  Mu intercept:     %.4f (mean)\n", mean(alpha_mu_draws)))
  if (!is.null(diagnostics$loo_elpd)) {
    cat(sprintf("  LOO-ELPD:        %.1f\n", diagnostics$loo_elpd))
  }

  # Feature importance summary
  cat("\n--- Feature Coefficients (posterior mean) ---\n")
  for (p in 1:n_features) {
    cat(sprintf("  %-20s %.4f\n", feature_names[p], mean(beta_mu_draws[, p])))
  }
}
