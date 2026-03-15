#!/usr/bin/env Rscript
# export_posterior.R -- Export brms posterior draws to JSON for Python inference.
#
# Converts the fitted brms model into the JSON artifact format expected by
# WeatherBayesianExpert.load():
#
#   {
#     "model_type": "brms_hierarchical_bias",
#     "domain": "weather",
#     "version": 1,
#     "n_draws": N,
#     "feature_names": ["forecast_temp"],
#     "fixed_effects": {
#       "intercept": [draws...],
#       "forecast_temp": [draws...]
#     },
#     "random_effects": {
#       "city": {"CHI": [draws...], "NYC": [draws...], ...},
#       "season": {"summer": [draws...], "winter": [draws...]},
#       "city:season": {"CHI:summer": [draws...], ...}
#     },
#     "diagnostics": {"max_rhat": ..., "min_ess_ratio": ..., "loo_elpd": ...},
#     "bias_posteriors": {},
#     "sigma_obs": sigma_estimate
#   }
#
# Can be called standalone or sourced from train_weather.R.
#
# Usage:
#   Rscript export_posterior.R \
#     --model models/weather_bayesian_v1/bayesian/brms_weather_bias.rds \
#     --output models/weather_bayesian_v1/bayesian/

suppressPackageStartupMessages({
  library(brms)
  library(tidyverse)
  library(jsonlite)
})

export_posterior <- function(fit, output_dir, df = NULL) {
  #' Export brms posterior draws to JSON artifact.
  #'
  #' @param fit A fitted brms model object.
  #' @param output_dir Directory to write posterior.json.
  #' @param df Optional training data (for additional metadata).

  dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

  # -- Extract posterior draws ------------------------------------------------

  draws <- as_draws_df(fit)
  n_draws <- nrow(draws)

  cat(sprintf("Exporting %d posterior draws\n", n_draws))

  # -- Fixed effects ----------------------------------------------------------

  # Intercept
  intercept_draws <- as.numeric(draws$b_Intercept)

  # forecast_temp coefficient
  forecast_temp_draws <- as.numeric(draws$b_forecast_temp)

  fixed_effects <- list(
    intercept     = intercept_draws,
    forecast_temp = forecast_temp_draws
  )

  # -- Random effects ---------------------------------------------------------

  random_effects <- list()

  # City random effects: r_city[LEVEL,Intercept]
  city_cols <- grep("^r_city\\[", colnames(draws), value = TRUE)
  if (length(city_cols) > 0) {
    city_re <- list()
    for (col in city_cols) {
      # Extract city name from r_city[CITYNAME,Intercept]
      city_name <- gsub("r_city\\[(.+),Intercept\\]", "\\1", col)
      city_re[[city_name]] <- as.numeric(draws[[col]])
    }
    random_effects[["city"]] <- city_re
  }

  # Season random effects: r_season[LEVEL,Intercept]
  season_cols <- grep("^r_season\\[", colnames(draws), value = TRUE)
  if (length(season_cols) > 0) {
    season_re <- list()
    for (col in season_cols) {
      season_name <- gsub("r_season\\[(.+),Intercept\\]", "\\1", col)
      season_re[[season_name]] <- as.numeric(draws[[col]])
    }
    random_effects[["season"]] <- season_re
  }

  # City:season interaction random effects
  interaction_cols <- grep("^r_city:season\\[", colnames(draws), value = TRUE)
  if (length(interaction_cols) > 0) {
    interaction_re <- list()
    for (col in interaction_cols) {
      # Extract "CITY_SEASON" from r_city:season[CITY_SEASON,Intercept]
      raw_name <- gsub("r_city:season\\[(.+),Intercept\\]", "\\1", col)
      # brms encodes the interaction as "CITY_SEASON" where the separator
      # is the LAST underscore (since city names like "new_york" contain
      # underscores but season names like "summer" do not).
      # Split on the last underscore to get city and season parts,
      # then join with colon for our JSON format.
      last_underscore <- regexpr("_[^_]+$", raw_name)
      if (last_underscore > 0) {
        city_part <- substr(raw_name, 1, last_underscore - 1)
        season_part <- substr(raw_name, last_underscore + 1, nchar(raw_name))
        interaction_name <- paste0(city_part, ":", season_part)
      } else {
        # Fallback: no underscore found, use raw name
        interaction_name <- raw_name
      }
      interaction_re[[interaction_name]] <- as.numeric(draws[[col]])
    }
    random_effects[["city:season"]] <- interaction_re
  }

  # -- Diagnostics ------------------------------------------------------------

  rhat_vals <- rhat(fit)
  ess_vals <- neff_ratio(fit)

  diagnostics <- list(
    max_rhat      = max(rhat_vals, na.rm = TRUE),
    min_ess_ratio = min(ess_vals, na.rm = TRUE)
  )

  # Add LOO if possible
  tryCatch({
    loo_result <- loo(fit)
    diagnostics$loo_elpd    <- loo_result$estimates["elpd_loo", "Estimate"]
    diagnostics$loo_elpd_se <- loo_result$estimates["elpd_loo", "SE"]
  }, error = function(e) {
    cat(sprintf("Warning: LOO computation failed: %s\n", e$message))
  })

  # -- Sigma (observation noise) ----------------------------------------------
  # The residual SD from the model is our best estimate of sigma_obs
  # for the conjugate online updating.

  sigma_draws <- as.numeric(draws$sigma)
  sigma_obs <- median(sigma_draws)

  cat(sprintf("Residual sigma: median=%.3f, mean=%.3f\n",
              sigma_obs, mean(sigma_draws)))

  # -- Assemble artifact ------------------------------------------------------

  artifact <- list(
    model_type      = "brms_hierarchical_bias",
    domain          = "weather",
    version         = 1L,
    n_draws         = n_draws,
    feature_names   = list("forecast_temp"),
    fixed_effects   = fixed_effects,
    random_effects  = random_effects,
    diagnostics     = diagnostics,
    bias_posteriors = list(),
    sigma_obs       = sigma_obs
  )

  # Add training metadata if available
  if (!is.null(df)) {
    artifact$training_info <- list(
      n_observations = nrow(df),
      n_cities       = n_distinct(df$city),
      cities         = sort(unique(as.character(df$city))),
      date_range     = c(
        min(df$date, na.rm = TRUE),
        max(df$date, na.rm = TRUE)
      )
    )
  }

  # -- Write JSON -------------------------------------------------------------

  json_path <- file.path(output_dir, "posterior.json")
  write_json(artifact, json_path, pretty = TRUE, auto_unbox = TRUE)

  cat(sprintf("Posterior artifact written to %s\n", json_path))
  cat(sprintf("  Fixed effects:  intercept + %d features\n",
              length(fixed_effects) - 1))
  cat(sprintf("  Random effects: %s\n",
              paste(names(random_effects), collapse = ", ")))
  cat(sprintf("  Draws: %d\n", n_draws))

  invisible(artifact)
}


# -- Standalone execution ----------------------------------------------------

if (!interactive() && length(commandArgs(trailingOnly = TRUE)) > 0) {
  args <- commandArgs(trailingOnly = TRUE)

  parse_arg <- function(flag, default = NULL) {
    idx <- which(args == flag)
    if (length(idx) == 0) return(default)
    return(args[idx + 1])
  }

  model_path <- parse_arg("--model",
                           "models/weather_bayesian_v1/bayesian/brms_weather_bias.rds")
  output_dir <- parse_arg("--output",
                           "models/weather_bayesian_v1/bayesian/")

  cat(sprintf("Loading model from %s\n", model_path))
  fit <- readRDS(model_path)

  export_posterior(fit, output_dir)
  cat("Done.\n")
}
