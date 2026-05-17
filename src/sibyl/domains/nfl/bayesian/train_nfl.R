#!/usr/bin/env Rscript
# train_nfl.R — Train NFL hierarchical Bayesian model via brms
#
# Model: win ~ (1|home_team) + (1|away_team) + spread_diff + rest_days + injury_load
# Data:  PostgreSQL games table (localhost:5433/sibyl, override via DB_HOST/DB_PORT/DB_NAME)
# Output: posterior draws exported via export_posterior.R
#
# Requirements:
#   install.packages(c("brms", "DBI", "RPostgres", "cmdstanr"))
#   cmdstanr::install_cmdstan()
#
# Usage:
#   Rscript train_nfl.R [output_dir]
#   Rscript train_nfl.R models/nfl_v3/bayesian

suppressPackageStartupMessages({
  library(brms)
  library(DBI)
  library(RPostgres)
})

# -- Configuration -------------------------------------------------------------

args <- commandArgs(trailingOnly = TRUE)
output_dir <- if (length(args) >= 1) args[1] else "models/nfl_bayesian_v1/bayesian"
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)

cat("Output directory:", output_dir, "\n")

# -- Database Connection -------------------------------------------------------

pg_user <- Sys.getenv("PGUSER")
pg_pass <- Sys.getenv("PGPASSWORD")
if (nchar(pg_user) == 0 || nchar(pg_pass) == 0) {
  stop("PGUSER and PGPASSWORD environment variables are required")
}

con <- dbConnect(
  Postgres(),
  dbname   = Sys.getenv("DB_NAME", "sibyl"),
  host     = Sys.getenv("DB_HOST", "localhost"),
  port     = as.integer(Sys.getenv("DB_PORT", "5433")),
  user     = pg_user,
  password = pg_pass
)

cat("Connected to PostgreSQL\n")

# -- Data Query ----------------------------------------------------------------
# Pull completed games with spread and injury features.
# The `games` table has: season, week, home_team, away_team, home_score, away_score,
# spread_line (vegas spread), and other fields.
# Injury load comes from team_injury_load table if available.

query <- "
SELECT
    g.season,
    g.week,
    g.home_team,
    g.away_team,
    CASE WHEN g.home_score > g.away_score THEN 1 ELSE 0 END AS win,
    COALESCE(g.spread_close, 0) AS spread_diff,
    COALESCE(
        EXTRACT(EPOCH FROM g.kickoff - LAG(g.kickoff) OVER (
            PARTITION BY g.home_team ORDER BY g.season, g.week
        )) / 86400.0,
        7.0
    ) AS rest_days,
    COALESCE(hil.injury_severity_index, 0) AS injury_load
FROM games g
LEFT JOIN team_injury_load hil
    ON g.season = hil.season
    AND g.week = hil.week
    AND g.home_team = hil.team
WHERE g.home_score IS NOT NULL
    AND g.away_score IS NOT NULL
    AND g.season >= 2018
ORDER BY g.season, g.week
"

cat("Querying games data...\n")
df <- dbGetQuery(con, query)
dbDisconnect(con)

cat(sprintf("Loaded %d games (%d-%d seasons)\n",
    nrow(df), min(df$season), max(df$season)))

# -- Data Preparation ----------------------------------------------------------

# Ensure factor levels for team random effects
df$home_team <- as.factor(df$home_team)
df$away_team <- as.factor(df$away_team)

# Standardize continuous predictors for better sampling
df$spread_diff_z <- scale(df$spread_diff)[, 1]
df$rest_days_z   <- scale(df$rest_days)[, 1]
df$injury_load_z <- scale(df$injury_load)[, 1]

# Store scaling params for export
scaling <- list(
  spread_diff_mean = mean(df$spread_diff, na.rm = TRUE),
  spread_diff_sd   = sd(df$spread_diff, na.rm = TRUE),
  rest_days_mean   = mean(df$rest_days, na.rm = TRUE),
  rest_days_sd     = sd(df$rest_days, na.rm = TRUE),
  injury_load_mean = mean(df$injury_load, na.rm = TRUE),
  injury_load_sd   = sd(df$injury_load, na.rm = TRUE)
)

cat(sprintf("Scaling params: spread_diff(%.2f, %.2f), rest_days(%.2f, %.2f), injury_load(%.4f, %.4f)\n",
    scaling$spread_diff_mean, scaling$spread_diff_sd,
    scaling$rest_days_mean, scaling$rest_days_sd,
    scaling$injury_load_mean, scaling$injury_load_sd))

# -- Model Specification -------------------------------------------------------
# Hierarchical logistic regression with partial pooling on team intercepts.
# Priors:
#   - Fixed intercept: N(0, 2) — weak, centered near 50/50
#   - Fixed slopes: N(0, 1) — moderate regularization
#   - Team SD: half-t(3, 0, 1) — partial pooling toward grand mean
# Uses cmdstanr backend for faster sampling.

cat("Fitting brms model...\n")

fit <- brm(
  win ~ spread_diff_z + rest_days_z + injury_load_z +
        (1 | home_team) + (1 | away_team),
  data    = df,
  family  = bernoulli(link = "logit"),
  prior   = c(
    prior(normal(0, 2),        class = "Intercept"),
    prior(normal(0, 1),        class = "b"),
    prior(student_t(3, 0, 1),  class = "sd")
  ),
  iter    = 4000,
  warmup  = 1000,
  chains  = 4,
  cores   = 4,
  seed    = 42,
  backend = "cmdstanr",
  silent  = 2,
  control = list(adapt_delta = 0.95, max_treedepth = 12)
)

cat("Model fitted.\n")

# -- Diagnostics ---------------------------------------------------------------

cat("\n=== Model Summary ===\n")
print(summary(fit))

# Check Rhat and ESS
rhat_vals <- rhat(fit)
max_rhat <- max(rhat_vals, na.rm = TRUE)
cat(sprintf("\nMax Rhat: %.4f (should be < 1.01)\n", max_rhat))

if (max_rhat > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max_rhat, 4),
             "— not saving model artifact"))
}

# Save model to disk (only after convergence check passes)
saveRDS(fit, file.path(output_dir, "brms_nfl_bias.rds"))
cat(sprintf("Model saved to %s\n", file.path(output_dir, "brms_nfl_bias.rds")))

loo_result <- loo(fit)
cat(sprintf("LOO-ELPD: %.2f (SE: %.2f)\n",
    loo_result$estimates["elpd_loo", "Estimate"],
    loo_result$estimates["elpd_loo", "SE"]))

# -- Export Posterior ----------------------------------------------------------

cat("\nExporting posterior draws...\n")
# Try multiple paths to find export_posterior.R
export_script <- "src/sibyl/domains/nfl/bayesian/export_posterior.R"
if (!file.exists(export_script)) {
  this_dir <- tryCatch(
    dirname(sys.frame(1)$ofile),
    error = function(e) {
      f <- grep("--file=", commandArgs(trailingOnly = FALSE), value = TRUE)
      if (length(f) > 0) dirname(sub("^--file=", "", f[1])) else "."
    }
  )
  export_script <- file.path(this_dir, "export_posterior.R")
}
source(export_script)
export_posterior(fit, output_dir, scaling)

cat("\nDone. Artifacts saved to:", output_dir, "\n")
