#!/usr/bin/env Rscript
# Export brms posterior draws to JSON artifact for Python inference.
#
# Called by train_nhl.R after model fitting.
# Produces posterior.json in the Sibyl BayesianExpert artifact format.
#
# The NHL model has 4 random-effect groups (home_team, away_team,
# goalie_home, goalie_away), exported into the "random_effects" dict.

suppressPackageStartupMessages({
  library(brms)
  library(posterior)
  library(jsonlite)
})

export_nhl_posterior <- function(fit, output_dir, feature_names) {
  # Extract posterior draws as a matrix
  draws <- as_draws_matrix(fit)
  n_draws <- nrow(draws)
  n_features <- length(feature_names)

  cat(sprintf("Exporting %d posterior draws for %d features + 4 RE groups\n",
              n_draws, n_features))

  # --- Fixed effects ---
  fixed_effects <- list()

  # Intercept
  intercept_col <- "b_Intercept"
  fixed_effects[["intercept"]] <- as.numeric(draws[, intercept_col])

  # Feature coefficients (brms names them b_<feature_name>)
  for (fname in feature_names) {
    col_name <- paste0("b_", fname)
    if (col_name %in% colnames(draws)) {
      fixed_effects[[fname]] <- as.numeric(draws[, col_name])
    } else {
      # Feature not in model -- zero draws
      cat(sprintf("  WARNING: %s not found in posterior, using zeros\n", col_name))
      fixed_effects[[fname]] <- rep(0.0, n_draws)
    }
  }

  # --- Random effects ---
  # brms stores group-level effects as r_<group>[<level>,Intercept]
  random_effects <- list()

  re_groups <- c("home_team", "away_team", "goalie_home", "goalie_away")
  for (group in re_groups) {
    # Find all columns matching this group
    pattern <- paste0("^r_", group, "\\[(.+),Intercept\\]$")
    matching_cols <- grep(pattern, colnames(draws), value = TRUE)

    if (length(matching_cols) == 0) {
      cat(sprintf("  WARNING: No random effects found for group '%s'\n", group))
      next
    }

    group_effects <- list()
    for (col in matching_cols) {
      # Extract level name from column name
      level <- sub(pattern, "\\1", col)
      group_effects[[level]] <- as.numeric(draws[, col])
    }

    random_effects[[group]] <- group_effects
    cat(sprintf("  %s: %d levels\n", group, length(group_effects)))
  }

  # --- Diagnostics ---
  summary_df <- summarise_draws(draws)
  rhat_vals <- summary_df$rhat[!is.na(summary_df$rhat)]
  ess_bulk_vals <- summary_df$ess_bulk[!is.na(summary_df$ess_bulk)]

  diagnostics <- list(
    rhat_max = max(rhat_vals),
    rhat_mean = mean(rhat_vals),
    ess_bulk_min = min(ess_bulk_vals),
    ess_bulk_median = median(ess_bulk_vals),
    n_divergent = sum(nuts_params(fit)$Value[nuts_params(fit)$Parameter == "divergent__"]),
    n_max_treedepth = sum(nuts_params(fit)$Value[nuts_params(fit)$Parameter == "treedepth__"] >=
                          fit$fit@sim$pars_oi_dims$control$max_treedepth %||% 12)
  )

  # LOO-ELPD
  tryCatch({
    loo_result <- loo(fit)
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_p_eff <- loo_result$estimates["p_loo", "Estimate"]
    cat(sprintf("  LOO-ELPD: %.1f (p_eff: %.1f)\n",
                diagnostics$loo_elpd, diagnostics$loo_p_eff))
  }, error = function(e) {
    cat("  LOO-ELPD computation skipped:", conditionMessage(e), "\n")
  })

  # --- Build artifact ---
  artifact <- list(
    model_type = "brms_hierarchical",
    domain = "nhl",
    version = 1,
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

  # Print diagnostics summary
  cat("\n--- Posterior Diagnostics ---\n")
  cat(sprintf("  Rhat max:        %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:       %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:    %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median: %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  Divergences:     %d\n", diagnostics$n_divergent))

  # Also export group-level SD posteriors for diagnostics
  sd_params <- grep("^sd_", colnames(draws), value = TRUE)
  if (length(sd_params) > 0) {
    cat("\n--- Random Effect SDs (posterior mean) ---\n")
    for (p in sd_params) {
      cat(sprintf("  %s: %.3f\n", p, mean(draws[, p])))
    }
  }
}
