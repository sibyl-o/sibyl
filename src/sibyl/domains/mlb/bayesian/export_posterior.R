#!/usr/bin/env Rscript
# Export cmdstanr posterior draws to JSON artifact for Python inference.
#
# V3: Updated from brms to cmdstanr output format.
# Exports draws from mlb_hierarchical.stan (non-centered parameterization).
#
# The MLB model has 4 random effect groups:
#   - home_team  (~30 levels)
#   - away_team  (~30 levels)
#   - starter_home (~100-200 levels)
#   - starter_away (~100-200 levels)
#
# Un-standardizes fixed-effect coefficients so Python can use raw features.
# Random effects are already on the logit scale (no un-standardization needed).
#
# Called by train_mlb.R after model fitting.
# Produces posterior.json in the Sibyl BayesianExpert artifact format.

suppressPackageStartupMessages({
  library(posterior)
  library(jsonlite)
})

export_mlb_posterior <- function(fit, output_dir, feature_names, stan_data = NULL) {
  draws <- fit$draws(format = "draws_matrix")
  n_draws <- nrow(draws)
  n_features <- length(feature_names)

  cat(sprintf("Exporting %d posterior draws for %d features + 4 RE groups\n",
              n_draws, n_features))

  # Check for standardization metadata
  has_std <- !is.null(stan_data) && !is.null(stan_data$X_means) && !is.null(stan_data$X_sds)

  if (has_std) {
    cat("  Un-standardizing coefficients for raw-scale Python inference\n")
    X_means <- stan_data$X_means
    X_sds <- stan_data$X_sds
  }

  # --- Fixed effects ---
  fixed_effects <- list()

  # Intercept (alpha)
  alpha_draws <- as.numeric(draws[, "alpha"])

  # Feature coefficients (beta[1], beta[2], ...)
  beta_draws <- matrix(0, nrow = n_draws, ncol = n_features)
  for (p in seq_len(n_features)) {
    col_name <- sprintf("beta[%d]", p)
    beta_draws[, p] <- as.numeric(draws[, col_name])
  }

  # Un-standardize: beta_raw = beta_std / X_sd
  #                 alpha_raw = alpha_std - sum(beta_std * X_mean / X_sd)
  if (has_std) {
    for (d in seq_len(n_draws)) {
      alpha_draws[d] <- alpha_draws[d] - sum(beta_draws[d, ] * X_means / X_sds)
      beta_draws[d, ] <- beta_draws[d, ] / X_sds
    }
  }

  fixed_effects[["intercept"]] <- alpha_draws
  for (p in seq_len(n_features)) {
    fixed_effects[[feature_names[p]]] <- beta_draws[, p]
  }

  # --- Random effects ---
  re_groups <- c("home_team", "away_team", "starter_home", "starter_away")
  re_n_names <- c("N_home_team", "N_away_team", "N_starter_home", "N_starter_away")
  re_level_names <- c("home_team_levels", "away_team_levels",
                       "starter_home_levels", "starter_away_levels")
  re_param_prefix <- c("re_home_team", "re_away_team", "re_starter_home", "re_starter_away")

  random_effects <- list()

  for (g in seq_along(re_groups)) {
    group <- re_groups[g]
    prefix <- re_param_prefix[g]

    # Get level count
    n_levels <- if (!is.null(stan_data)) {
      stan_data[[re_n_names[g]]]
    } else {
      # Infer from column names
      pattern <- paste0("^", prefix, "\\[")
      sum(grepl(pattern, colnames(draws)))
    }

    # Get level labels
    level_labels <- if (!is.null(stan_data) && !is.null(stan_data[[re_level_names[g]]])) {
      stan_data[[re_level_names[g]]]
    } else {
      as.character(seq_len(n_levels))
    }

    group_data <- list()
    for (j in seq_len(n_levels)) {
      col_name <- sprintf("%s[%d]", prefix, j)
      if (col_name %in% colnames(draws)) {
        group_data[[level_labels[j]]] <- as.numeric(draws[, col_name])
      }
    }

    random_effects[[group]] <- group_data
    cat(sprintf("  %s: %d levels\n", group, length(group_data)))
  }

  # --- Group-level SDs (posterior draws) ---
  sigma_names <- c("sigma_home_team", "sigma_away_team",
                    "sigma_starter_home", "sigma_starter_away")
  group_sds <- list()
  for (sname in sigma_names) {
    if (sname %in% colnames(draws)) {
      group_sds[[sname]] <- mean(as.numeric(draws[, sname]))
    }
  }

  # --- Diagnostics ---
  summ <- fit$summary()
  rhat_vals <- summ$rhat[!is.na(summ$rhat)]
  ess_bulk_vals <- summ$ess_bulk[!is.na(summ$ess_bulk)]

  diag_summary <- fit$diagnostic_summary()
  total_divergences <- sum(diag_summary$num_divergent)
  total_treedepth <- sum(diag_summary$num_max_treedepth)

  diagnostics <- list(
    rhat_max = max(rhat_vals),
    rhat_mean = mean(rhat_vals),
    ess_bulk_min = min(ess_bulk_vals),
    ess_bulk_median = median(ess_bulk_vals),
    n_divergences = total_divergences,
    n_max_treedepth = total_treedepth,
    n_re_home_team = length(random_effects[["home_team"]]),
    n_re_away_team = length(random_effects[["away_team"]]),
    n_re_starter_home = length(random_effects[["starter_home"]]),
    n_re_starter_away = length(random_effects[["starter_away"]]),
    group_sds = group_sds
  )

  # LOO-ELPD if log_lik is available
  tryCatch({
    library(loo)
    log_lik_draws <- fit$draws("log_lik", format = "draws_matrix")
    loo_result <- loo(log_lik_draws)
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_p_eff <- loo_result$estimates["p_loo", "Estimate"]
    cat(sprintf("  LOO-ELPD: %.1f (p_eff: %.1f)\n",
                diagnostics$loo_elpd, diagnostics$loo_p_eff))
  }, error = function(e) {
    cat("  LOO-ELPD computation skipped:", conditionMessage(e), "\n")
  })

  # --- Build artifact ---
  artifact <- list(
    model_type = "mlb_hierarchical_cmdstanr",
    domain = "mlb",
    version = 3,
    n_draws = n_draws,
    feature_names = feature_names,
    fixed_effects = fixed_effects,
    random_effects = random_effects,
    diagnostics = diagnostics
  )

  # Write JSON
  output_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, output_path, pretty = TRUE, auto_unbox = TRUE)
  cat(sprintf("\nPosterior artifact saved to: %s\n", output_path))

  # File size
  file_size_mb <- file.info(output_path)$size / 1024 / 1024
  cat(sprintf("  File size: %.1f MB\n", file_size_mb))

  # Print diagnostics summary
  cat("\n--- Posterior Diagnostics ---\n")
  cat(sprintf("  Rhat max:           %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:          %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:       %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median:    %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  Divergences:        %d\n", diagnostics$n_divergences))
  cat(sprintf("  Max treedepth hits: %d\n", diagnostics$n_max_treedepth))
  cat(sprintf("  RE levels: home_team=%d, away_team=%d, starter_home=%d, starter_away=%d\n",
              diagnostics$n_re_home_team, diagnostics$n_re_away_team,
              diagnostics$n_re_starter_home, diagnostics$n_re_starter_away))
  if (!is.null(diagnostics$loo_elpd)) {
    cat(sprintf("  LOO-ELPD:           %.1f\n", diagnostics$loo_elpd))
  }

  # Print group-level SD summaries
  cat("\n--- Group-level SD (posterior mean) ---\n")
  for (name in names(group_sds)) {
    cat(sprintf("  %s: %.4f\n", name, group_sds[[name]]))
  }
}
