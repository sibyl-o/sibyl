#!/usr/bin/env Rscript
# export_posterior.R — Export brms posterior draws to JSON for Python inference
#
# Exports:
#   posterior.json — Full posterior artifact compatible with BayesianExpert.load()
#     - fixed_effects: {intercept: [...], spread_diff: [...], ...}
#     - random_effects: {home_team: {KC: [...], ...}, away_team: {KC: [...], ...}}
#     - diagnostics: {max_rhat, min_ess_bulk, loo_elpd, loo_se}
#     - scaling: {spread_diff_mean, spread_diff_sd, ...}
#
# The Python BayesianExpert uses un-standardized feature names (spread_diff,
# rest_days, injury_load), so the coefficient draws are exported on the
# standardized scale. The Python side will need to standardize inputs using
# the exported scaling parameters, OR the coefficients can be un-standardized
# here. We export BOTH: z-scale draws (for direct use with standardized inputs)
# and the scaling params (so Python can standardize at inference time).
#
# Usage:
#   source("export_posterior.R")
#   export_posterior(fit, "models/nfl_bayesian_v1/bayesian", scaling)

suppressPackageStartupMessages({
  library(jsonlite)
})

export_posterior <- function(fit, output_dir, scaling = NULL) {
  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

  # -- Extract posterior draws -------------------------------------------------

  # Fixed effects draws: matrix (n_draws x n_params)
  fixed_draws <- as.matrix(fit, variable = "^b_", regex = TRUE)
  n_draws <- nrow(fixed_draws)

  cat(sprintf("Extracting %d posterior draws\n", n_draws))

  # Map brms parameter names to clean feature names
  # brms names: b_Intercept, b_spread_diff_z, b_rest_days_z, b_injury_load_z
  param_names <- colnames(fixed_draws)
  cat("Fixed effect parameters:", paste(param_names, collapse = ", "), "\n")

  # Intercept
  intercept_col <- grep("Intercept", param_names, value = TRUE)
  intercept_draws <- as.numeric(fixed_draws[, intercept_col])

  # Feature coefficients (order matters — must match Python feature_names)
  feature_map <- list(
    spread_diff  = "b_spread_diff_z",
    rest_days    = "b_rest_days_z",
    injury_load  = "b_injury_load_z"
  )

  feature_names <- names(feature_map)
  fixed_effects <- list(intercept = intercept_draws)

  for (fname in feature_names) {
    brms_name <- feature_map[[fname]]
    if (brms_name %in% param_names) {
      fixed_effects[[fname]] <- as.numeric(fixed_draws[, brms_name])
    } else {
      cat(sprintf("WARNING: %s not found in draws, using zeros\n", brms_name))
      fixed_effects[[fname]] <- rep(0, n_draws)
    }
  }

  # -- Random effects ----------------------------------------------------------

  # Extract team random intercepts
  # brms stores as r_home_team[KC,Intercept], r_away_team[BUF,Intercept], etc.
  random_effects <- list()

  for (group_var in c("home_team", "away_team")) {
    re_pattern <- sprintf("^r_%s\\[", group_var)
    re_draws <- as.matrix(fit, variable = re_pattern, regex = TRUE)

    if (ncol(re_draws) == 0) {
      cat(sprintf("WARNING: No random effects found for %s\n", group_var))
      next
    }

    group_effects <- list()
    re_names <- colnames(re_draws)
    cat(sprintf("Found %d levels for %s\n", length(re_names), group_var))

    for (re_name in re_names) {
      # Extract team abbreviation from "r_home_team[KC,Intercept]"
      team <- gsub(sprintf("r_%s\\[([^,]+),.*\\]", group_var), "\\1", re_name)
      group_effects[[team]] <- as.numeric(re_draws[, re_name])
    }

    random_effects[[group_var]] <- group_effects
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
    model_type     = "nfl_hierarchical_brms",
    domain         = "nfl",
    version        = 1,
    n_draws        = n_draws,
    feature_names  = feature_names,
    fixed_effects  = fixed_effects,
    random_effects = random_effects,
    diagnostics    = diagnostics
  )

  # Include scaling params if provided
  if (!is.null(scaling)) {
    artifact$scaling <- scaling
  }

  # -- Write JSON --------------------------------------------------------------

  json_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, json_path, auto_unbox = TRUE, digits = 8, pretty = TRUE)

  cat(sprintf("Posterior artifact saved to %s\n", json_path))
  cat(sprintf("  Fixed effects: %d features x %d draws\n",
      length(feature_names), n_draws))
  cat(sprintf("  Random effects: %d groups\n", length(random_effects)))

  for (gv in names(random_effects)) {
    cat(sprintf("    %s: %d levels\n", gv, length(random_effects[[gv]])))
  }

  invisible(artifact)
}
