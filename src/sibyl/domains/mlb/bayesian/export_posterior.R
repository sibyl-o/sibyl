#!/usr/bin/env Rscript
# Export brms posterior draws to JSON artifact for Python inference.
#
# Called by train_mlb.R after model fitting.
# Produces posterior.json in the Sibyl BayesianExpert artifact format.
#
# The MLB model has 4 random effect groups:
#   - home_team  (~30 levels)
#   - away_team  (~30 levels)
#   - starter_home (~100-200 levels)
#   - starter_away (~100-200 levels)
#
# This is the largest random effect export in Sibyl.

suppressPackageStartupMessages({
  library(brms)
  library(jsonlite)
})

export_mlb_posterior <- function(fit, output_dir, feature_names) {
  # Extract posterior draws as matrix
  draws <- as_draws_matrix(fit)
  n_draws <- nrow(draws)
  n_features <- length(feature_names)

  cat(sprintf("Exporting %d posterior draws for %d features + 4 RE groups\n",
              n_draws, n_features))

  # --- Fixed effects ---
  fixed_effects <- list()

  # Intercept
  fixed_effects[["intercept"]] <- as.numeric(draws[, "b_Intercept"])

  # Feature coefficients (brms names them b_<feature>)
  for (fname in feature_names) {
    col_name <- paste0("b_", fname)
    if (col_name %in% colnames(draws)) {
      fixed_effects[[fname]] <- as.numeric(draws[, col_name])
    } else {
      cat(sprintf("  WARNING: coefficient %s not found in draws\n", col_name))
      fixed_effects[[fname]] <- rep(0, n_draws)
    }
  }

  # --- Random effects ---
  # brms names random intercepts as r_<group>[<level>,Intercept]
  random_effects <- list()
  re_groups <- c("home_team", "away_team", "starter_home", "starter_away")

  for (group in re_groups) {
    # Find all columns matching this group pattern
    pattern <- paste0("^r_", group, "\\[(.+),Intercept\\]$")
    matching_cols <- grep(pattern, colnames(draws), value = TRUE)

    if (length(matching_cols) == 0) {
      cat(sprintf("  No random effects found for group '%s'\n", group))
      random_effects[[group]] <- list()
      next
    }

    group_data <- list()
    for (col in matching_cols) {
      # Extract level name from column name
      level <- sub(pattern, "\\1", col)
      group_data[[level]] <- as.numeric(draws[, col])
    }

    random_effects[[group]] <- group_data
    cat(sprintf("  %s: %d levels\n", group, length(group_data)))
  }

  # --- Diagnostics ---
  summary_fit <- summary(fit)

  # Get Rhat and ESS from the summary
  fixed_summary <- summary_fit$fixed
  rhat_vals <- fixed_summary$Rhat
  ess_bulk_vals <- fixed_summary$Bulk_ESS

  # Also check random effect diagnostics
  for (group in re_groups) {
    re_summary <- summary_fit$random[[group]]
    if (!is.null(re_summary)) {
      rhat_vals <- c(rhat_vals, re_summary$Rhat)
      ess_bulk_vals <- c(ess_bulk_vals, re_summary$Bulk_ESS)
    }
  }

  rhat_vals <- rhat_vals[!is.na(rhat_vals)]
  ess_bulk_vals <- ess_bulk_vals[!is.na(ess_bulk_vals)]

  diagnostics <- list(
    rhat_max = max(rhat_vals),
    rhat_mean = mean(rhat_vals),
    ess_bulk_min = min(ess_bulk_vals),
    ess_bulk_median = median(ess_bulk_vals),
    n_re_home_team = length(random_effects[["home_team"]]),
    n_re_away_team = length(random_effects[["away_team"]]),
    n_re_starter_home = length(random_effects[["starter_home"]]),
    n_re_starter_away = length(random_effects[["starter_away"]])
  )

  # Try to compute LOO-ELPD if loo package is available
  tryCatch({
    library(loo)
    loo_result <- loo(fit)
    diagnostics$loo_elpd <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_p_eff <- loo_result$estimates["p_loo", "Estimate"]
    cat(sprintf("  LOO-ELPD: %.1f (p_eff: %.1f)\n",
                diagnostics$loo_elpd, diagnostics$loo_p_eff))
  }, error = function(e) {
    cat("  LOO-ELPD computation skipped:", conditionMessage(e), "\n")
  })

  # --- Group-level SD (population-level shrinkage) ---
  sd_cols <- grep("^sd_", colnames(draws), value = TRUE)
  group_sds <- list()
  for (col in sd_cols) {
    group_sds[[col]] <- mean(as.numeric(draws[, col]))
  }
  diagnostics$group_sds <- group_sds

  # --- Build artifact ---
  artifact <- list(
    model_type = "mlb_hierarchical_brms",
    domain = "mlb",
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

  # File size (the pitcher RE draws can be large)
  file_size_mb <- file.info(output_path)$size / 1024 / 1024
  cat(sprintf("  File size: %.1f MB\n", file_size_mb))

  # Print diagnostics summary
  cat("\n--- Posterior Diagnostics ---\n")
  cat(sprintf("  Rhat max:        %.4f\n", diagnostics$rhat_max))
  cat(sprintf("  Rhat mean:       %.4f\n", diagnostics$rhat_mean))
  cat(sprintf("  ESS bulk min:    %.0f\n", diagnostics$ess_bulk_min))
  cat(sprintf("  ESS bulk median: %.0f\n", diagnostics$ess_bulk_median))
  cat(sprintf("  RE levels: home_team=%d, away_team=%d, starter_home=%d, starter_away=%d\n",
              diagnostics$n_re_home_team, diagnostics$n_re_away_team,
              diagnostics$n_re_starter_home, diagnostics$n_re_starter_away))
  if (!is.null(diagnostics$loo_elpd)) {
    cat(sprintf("  LOO-ELPD:        %.1f\n", diagnostics$loo_elpd))
  }

  # Print group-level SD summaries
  cat("\n--- Group-level SD (posterior mean) ---\n")
  for (name in names(group_sds)) {
    cat(sprintf("  %s: %.4f\n", name, group_sds[[name]]))
  }
}
