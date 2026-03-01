#!/usr/bin/env Rscript
# Export distributional Stan posterior draws to JSON artifact for Python inference.
#
# V3: identical to v2 export, for use with improved MCMC settings.
# V2 additions over v1:
#   - Exports log_sigma per regime (constant sigma, not feature-dependent)
#   - Sets is_distributional=true in artifact
#   - Un-standardizes mu coefficients from standardized feature/outcome space
#   - Adjusts sigma for outcome scale: sigma_raw = exp(log_sigma_std) * y_sd
#
# Called by train_economics_v2.R after model fitting.
# Produces posterior.json in the Sibyl BayesianExpert v2 artifact format.

suppressPackageStartupMessages({
  library(posterior)
  library(jsonlite)
})

export_distributional_posterior <- function(fit, output_dir, feature_names, stan_data = NULL) {
  draws <- fit$draws(format = "draws_matrix")
  n_draws <- nrow(draws)
  n_features <- length(feature_names)
  K <- 2

  cat(sprintf("Exporting %d posterior draws for %d regimes, %d features (distributional)\n",
              n_draws, K, n_features))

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

  # --- Extract per-regime mu coefficients ---
  regimes <- list()
  sigma_draws_per_regime <- list()

  for (k in 1:K) {
    regime_mu <- list()

    # Location parameters: alpha_mu, beta_mu
    alpha_mu_name <- sprintf("alpha_mu[%d]", k)
    alpha_mu_draws <- as.numeric(draws[, alpha_mu_name])

    beta_mu_draws <- matrix(0, nrow = n_draws, ncol = n_features)
    for (p in 1:n_features) {
      beta_mu_name <- sprintf("beta_mu[%d,%d]", k, p)
      beta_mu_draws[, p] <- as.numeric(draws[, beta_mu_name])
    }

    # Constant log_sigma per regime
    log_sigma_name <- sprintf("log_sigma[%d]", k)
    log_sigma_draws <- as.numeric(draws[, log_sigma_name])

    # --- Un-standardize mu coefficients ---
    if (has_std) {
      for (d in 1:n_draws) {
        # beta_mu_raw = beta_mu_std / X_sd
        # alpha_mu_raw = alpha_mu_std - sum(beta_mu_std * X_mean / X_sd)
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
    # log(sigma_raw) = log_sigma_std + log(y_sd)
    if (has_y_std) {
      log_sigma_draws <- log_sigma_draws + log(y_sd)
    }

    # Store mu regime
    regime_mu[["intercept"]] <- alpha_mu_draws
    for (p in 1:n_features) {
      regime_mu[[feature_names[p]]] <- beta_mu_draws[, p]
    }
    regimes[[k]] <- regime_mu

    # Store sigma draws (constant per regime — just intercept, no feature betas)
    sigma_draws_per_regime[[k]] <- list(
      intercept = log_sigma_draws
    )
  }

  # --- Transition matrix ---
  trans_matrix <- matrix(0, nrow = K, ncol = K)
  for (i in 1:K) {
    for (j in 1:K) {
      param_name <- sprintf("transition[%d,%d]", i, j)
      trans_matrix[i, j] <- mean(draws[, param_name])
    }
  }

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
    model_type = "stan_regime_switching",
    domain = "economics",
    version = 3,
    is_distributional = TRUE,
    sigma_constant = TRUE,
    n_draws = n_draws,
    n_regimes = K,
    regime_names = c("hawkish", "dovish"),
    feature_names = feature_names,
    regimes = regimes,
    sigma_regimes = sigma_draws_per_regime,
    transition_matrix = lapply(1:K, function(i) as.numeric(trans_matrix[i, ])),
    regime_probs = c(0.5, 0.5),
    diagnostics = diagnostics
  )

  output_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, output_path, pretty = TRUE, auto_unbox = TRUE)
  cat(sprintf("V2 distributional posterior artifact saved to: %s\n", output_path))

  # Print diagnostics
  cat("\n--- Posterior Diagnostics ---\n")
  cat(sprintf("  Rhat max:        %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:       %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:    %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median: %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  Divergences:     %d\n", diagnostics$n_divergent))
  cat(sprintf("  Sigma regime 1:  %.4f (mean exp)\n", mean(exp(sigma_draws_per_regime[[1]]$intercept))))
  cat(sprintf("  Sigma regime 2:  %.4f (mean exp)\n", mean(exp(sigma_draws_per_regime[[2]]$intercept))))
  cat(sprintf("  Transition:      [[%.3f, %.3f], [%.3f, %.3f]]\n",
              trans_matrix[1,1], trans_matrix[1,2],
              trans_matrix[2,1], trans_matrix[2,2]))
  if (!is.null(diagnostics$loo_elpd)) {
    cat(sprintf("  LOO-ELPD:        %.1f\n", diagnostics$loo_elpd))
  }
}
