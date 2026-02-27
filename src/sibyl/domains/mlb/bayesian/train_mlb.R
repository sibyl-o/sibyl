#!/usr/bin/env Rscript
# Train hierarchical Bayesian logistic model for MLB win prediction.
#
# Model structure (brms formula):
#   win ~ (1|home_team) + (1|away_team) + (1|starter_home) + (1|starter_away)
#         + batting_features
#
# This is the largest random effect structure in Sibyl:
#   - 30 team random intercepts (home + away = 60 total)
#   - ~200 pitcher random intercepts (home + away = ~400 total)
#
# Pitcher identity dominates MLB game outcomes more than any other
# single factor, making the hierarchical partial-pooling structure
# particularly valuable.  Low-sample pitchers are shrunk toward the
# population mean automatically.
#
# Data: PostgreSQL mlb_games + mlb_pitching_stats + mlb_batting_stats
#       (localhost:5544, database devdb01)
#
# Usage:
#   Rscript train_mlb.R --output models/mlb_v1/bayesian
#   Rscript train_mlb.R --test          # Smoke test with synthetic data
#   Rscript train_mlb.R --cmdstanr      # Use cmdstanr backend (faster)
#   Rscript train_mlb.R --seasons 2022:2025
#
# Dependencies:
#   install.packages(c("brms", "jsonlite", "DBI", "RPostgres"))
#   # Optional for speed with 200+ pitcher levels:
#   install.packages("cmdstanr", repos = c("https://mc-stan.org/r-packages/"))
#   cmdstanr::install_cmdstan()

suppressPackageStartupMessages({
  library(brms)
  library(jsonlite)
  library(DBI)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/mlb_v1/bayesian"
test_mode <- FALSE
use_cmdstanr <- FALSE
seasons <- 2022:2025

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--test") {
    test_mode <- TRUE
    i <- i + 1
  } else if (args[i] == "--cmdstanr") {
    use_cmdstanr <- TRUE
    i <- i + 1
  } else if (args[i] == "--seasons" && i < length(args)) {
    parts <- strsplit(args[i + 1], ":")[[1]]
    seasons <- as.integer(parts[1]):as.integer(parts[2])
    i <- i + 2
  } else {
    i <- i + 1
  }
}

# --- Batting feature names (must match Python MLBFeatureExtractor output) ---
BATTING_FEATURES <- c(
  "home_ops", "away_ops",
  "home_slg", "away_slg",
  "home_obp", "away_obp",
  "home_iso", "away_iso",
  "home_bb_rate", "away_bb_rate",
  "home_so_rate", "away_so_rate",
  "ops_diff", "slg_diff"
)

# --- Data loading from PostgreSQL ---
load_mlb_data <- function(seasons) {
  cat("Connecting to PostgreSQL (localhost:5544/devdb01)...\n")
  con <- dbConnect(
    RPostgres::Postgres(),
    host = "localhost",
    port = 5544,
    dbname = "devdb01",
    user = "dro"
  )
  on.exit(dbDisconnect(con), add = TRUE)

  season_list <- paste(seasons, collapse = ",")

  # --- Fetch completed games with starters ---
  cat("  Fetching games...\n")
  games_sql <- sprintf("
    SELECT game_id, season, game_date, home_team, away_team,
           home_score, away_score, home_starter_id, away_starter_id
    FROM mlb_games
    WHERE season IN (%s)
      AND status = 'Final'
      AND home_starter_id IS NOT NULL
      AND away_starter_id IS NOT NULL
  ", season_list)
  games <- dbGetQuery(con, games_sql)
  cat(sprintf("  Games: %d rows\n", nrow(games)))

  # --- Fetch team batting stats ---
  cat("  Fetching batting stats...\n")
  batting_sql <- sprintf("
    SELECT season, team,
           AVG(ops)  AS team_ops,
           AVG(slg)  AS team_slg,
           AVG(obp)  AS team_obp,
           AVG(CASE WHEN ab > 0 THEN (slg - avg) ELSE 0 END) AS team_iso,
           AVG(CASE WHEN pa > 0 THEN CAST(bb AS REAL) / pa ELSE 0 END) AS team_bb_rate,
           AVG(CASE WHEN pa > 0 THEN CAST(so AS REAL) / pa ELSE 0 END) AS team_so_rate
    FROM mlb_batting_stats
    WHERE season IN (%s)
    GROUP BY season, team
  ", season_list)
  batting <- dbGetQuery(con, batting_sql)
  cat(sprintf("  Batting: %d team-seasons\n", nrow(batting)))

  # --- Build modeling DataFrame ---
  # Outcome: home win (1) or loss (0)
  games$win <- as.integer(games$home_score > games$away_score)

  # Cast starter IDs to character for random effect grouping
  games$starter_home <- as.character(games$home_starter_id)
  games$starter_away <- as.character(games$away_starter_id)

  # Merge home batting
  home_bat <- batting
  names(home_bat)[names(home_bat) == "team"] <- "home_team"
  names(home_bat)[names(home_bat) == "team_ops"] <- "home_ops"
  names(home_bat)[names(home_bat) == "team_slg"] <- "home_slg"
  names(home_bat)[names(home_bat) == "team_obp"] <- "home_obp"
  names(home_bat)[names(home_bat) == "team_iso"] <- "home_iso"
  names(home_bat)[names(home_bat) == "team_bb_rate"] <- "home_bb_rate"
  names(home_bat)[names(home_bat) == "team_so_rate"] <- "home_so_rate"
  games <- merge(games, home_bat, by = c("season", "home_team"), all.x = TRUE)

  # Merge away batting
  away_bat <- batting
  names(away_bat)[names(away_bat) == "team"] <- "away_team"
  names(away_bat)[names(away_bat) == "team_ops"] <- "away_ops"
  names(away_bat)[names(away_bat) == "team_slg"] <- "away_slg"
  names(away_bat)[names(away_bat) == "team_obp"] <- "away_obp"
  names(away_bat)[names(away_bat) == "team_iso"] <- "away_iso"
  names(away_bat)[names(away_bat) == "team_bb_rate"] <- "away_bb_rate"
  names(away_bat)[names(away_bat) == "team_so_rate"] <- "away_so_rate"
  games <- merge(games, away_bat, by = c("season", "away_team"), all.x = TRUE)

  # Compute differential features
  games$ops_diff <- games$home_ops - games$away_ops
  games$slg_diff <- games$home_slg - games$away_slg

  # Drop rows with NA batting stats
  complete <- complete.cases(games[, BATTING_FEATURES])
  games <- games[complete, ]

  cat(sprintf("  Final dataset: %d games, %d unique home starters, %d unique away starters\n",
              nrow(games),
              length(unique(games$starter_home)),
              length(unique(games$starter_away))))
  cat(sprintf("  Home win rate: %.3f\n", mean(games$win)))
  cat(sprintf("  Seasons: %s\n", paste(sort(unique(games$season)), collapse = ", ")))

  return(games)
}

# --- Synthetic data for testing ---
generate_synthetic_data <- function(n = 500) {
  set.seed(42)

  teams <- c("NYY", "BOS", "LAD", "HOU", "ATL", "SD", "PHI", "SEA",
             "TB", "CLE", "MIN", "TOR", "STL", "MIL", "ARI", "BAL",
             "TEX", "SF", "CHC", "MIA", "CIN", "DET", "KC", "LAA",
             "NYM", "PIT", "CHW", "COL", "OAK", "WAS")

  pitchers <- as.character(500001:500060)  # 60 synthetic pitcher IDs

  P <- length(BATTING_FEATURES)
  X <- matrix(rnorm(n * P, mean = 0, sd = 0.3), nrow = n, ncol = P)
  colnames(X) <- BATTING_FEATURES

  # Random team and pitcher assignments
  home_team <- sample(teams, n, replace = TRUE)
  away_team <- sample(teams, n, replace = TRUE)
  starter_home <- sample(pitchers, n, replace = TRUE)
  starter_away <- sample(pitchers, n, replace = TRUE)

  # True team effects (partial pooling)
  team_effects <- setNames(rnorm(length(teams), 0, 0.3), teams)
  pitcher_effects <- setNames(rnorm(length(pitchers), 0, 0.5), pitchers)

  # Generate outcomes
  eta <- (
    0.15 +  # home advantage intercept
    team_effects[home_team] - team_effects[away_team] +
    pitcher_effects[starter_home] - pitcher_effects[starter_away] +
    X %*% c(0.4, -0.3, 0.3, -0.2, 0.2, -0.15, 0.15, -0.1,
            0.1, -0.08, 0.08, -0.06, 0.5, 0.3)
  )
  win <- rbinom(n, 1, plogis(as.numeric(eta)))

  df <- data.frame(
    win = win,
    home_team = home_team,
    away_team = away_team,
    starter_home = starter_home,
    starter_away = starter_away,
    X,
    stringsAsFactors = FALSE
  )

  return(df)
}

# --- Model fitting ---
fit_model <- function(data, use_cmdstanr = FALSE) {
  # Build brms formula: fixed batting features + random intercepts
  fixed_terms <- paste(BATTING_FEATURES, collapse = " + ")
  formula_str <- sprintf("win ~ %s + (1|home_team) + (1|away_team) + (1|starter_home) + (1|starter_away)",
                         fixed_terms)
  cat(sprintf("Formula: %s\n\n", formula_str))

  bf <- brmsformula(as.formula(formula_str), family = bernoulli(link = "logit"))

  # Priors: weakly informative
  priors <- c(
    prior(normal(0, 2), class = "Intercept"),
    prior(normal(0, 1), class = "b"),
    prior(exponential(2), class = "sd", group = "home_team"),
    prior(exponential(2), class = "sd", group = "away_team"),
    prior(exponential(1), class = "sd", group = "starter_home"),
    prior(exponential(1), class = "sd", group = "starter_away")
  )

  # Choose backend
  backend <- if (use_cmdstanr) "cmdstanr" else "rstan"
  cat(sprintf("Backend: %s\n", backend))
  cat("Fitting model (4 chains, 2000 iterations)...\n")
  cat("  With ~200 pitcher levels this may take 20-60 minutes.\n")
  cat("  Consider --cmdstanr for faster sampling.\n\n")

  fit <- brm(
    bf,
    data = data,
    prior = priors,
    backend = backend,
    chains = 4,
    cores = 4,
    iter = 2000,
    warmup = 1000,
    seed = 42,
    control = list(adapt_delta = 0.95, max_treedepth = 12),
    silent = 0
  )

  return(fit)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl MLB Bayesian Training\n")
cat("  Model: win ~ batting + (1|team) + (1|starter)\n")
cat("  Random effects: 30 teams + ~200 pitchers (4 groups)\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  data <- generate_synthetic_data(n = 300)
} else {
  cat(sprintf("Loading MLB data for seasons %d-%d...\n",
              min(seasons), max(seasons)))
  data <- load_mlb_data(seasons)
}

cat(sprintf("\nData: N=%d games\n", nrow(data)))
cat(sprintf("  Teams: %d home, %d away\n",
            length(unique(data$home_team)),
            length(unique(data$away_team))))
cat(sprintf("  Pitchers: %d home, %d away\n",
            length(unique(data$starter_home)),
            length(unique(data$starter_away))))
cat(sprintf("  Features: %d batting\n", length(BATTING_FEATURES)))
cat(sprintf("Output: %s\n\n", output_dir))

# Fit model
fit <- fit_model(data, use_cmdstanr = use_cmdstanr)

# Diagnostics
cat("\n--- Model Summary ---\n")
print(summary(fit))

cat("\n--- Diagnostics ---\n")
rhat_vals <- rhat(fit)
cat(sprintf("  Rhat max:  %.4f\n", max(rhat_vals, na.rm = TRUE)))
cat(sprintf("  Rhat mean: %.4f\n", mean(rhat_vals, na.rm = TRUE)))

neff <- neff_ratio(fit)
cat(sprintf("  Neff ratio min:    %.4f\n", min(neff, na.rm = TRUE)))
cat(sprintf("  Neff ratio median: %.4f\n", median(neff, na.rm = TRUE)))

# Export posterior
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
source(file.path(dirname(sys.frame(1)$ofile %||% "."), "export_posterior.R"))
export_mlb_posterior(fit, output_dir, BATTING_FEATURES)

cat("\nDone! Artifact saved to: ", output_dir, "\n")
