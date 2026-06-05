#!/usr/bin/env Rscript
# Train hierarchical Bayesian logistic model for MLB win prediction (v3).
#
# Uses cmdstanr directly with mlb_hierarchical.stan (non-centered
# parameterization, 4 random effect groups).
#
# V3 changes from v1 (brms):
#   - Direct cmdstanr with custom Stan model (not brms formula)
#   - Rolling features from mlb_game_pitching + mlb_game_batting (leakage-free)
#   - Non-centered parameterization for ~200 pitcher random effects
#   - adapt_delta=0.97, max_treedepth=14, 4000 iter / 2000 warmup
#   - Standardizes features before fitting (un-standardized at export)
#
# Fixed effects (8-10 rolling features):
#   starter ERA diff, starter WHIP diff, team OPS diff,
#   bullpen ERA diff, Glicko-like rating diff (win% diff),
#   rest days diff, K-BB ratio diff, scoring trend diff
#
# Random effects (4 groups, non-centered):
#   home_team (~30), away_team (~30),
#   starter_home (~150-200), starter_away (~150-200)
#
# Data: PostgreSQL mlb_games + mlb_game_pitching + mlb_game_batting
#       (localhost:5544, database devdb01)
#
# Usage:
#   Rscript train_mlb.R --output models/mlb_v3/bayesian
#   Rscript train_mlb.R --test          # Smoke test with synthetic data
#   Rscript train_mlb.R --seasons 2022:2025
#   Rscript train_mlb.R --decay-half-life 3.0  # 3y half-life (MLB sabermetric default)
#   Rscript train_mlb.R --decay-half-life Inf  # uniform weighting
#
# Decay weighting: per-observation exponential decay
# 0.5^((current_season - season) / half_life) passed into Stan as a
# `weights` vector. The Stan model upweights recent rows via
# `target += weights[n] * bernoulli_logit_lpmf(...)`. Default 3y half-life
# matches the MLB sabermetric tradition (Davenport / Fangraphs Marcel
# projections weight current/prior/2-prior at 5/4/3) — much longer than
# NFL (1.5y) or NHL (2y) because MLB's per-team sample size is ~10x
# (162 vs 17-82 games/season).
#
# Dependencies:
#   install.packages(c("cmdstanr", "posterior", "jsonlite", "DBI", "RPostgres"))
#   cmdstanr::install_cmdstan()

suppressPackageStartupMessages({
  library(cmdstanr)
  library(posterior)
  library(jsonlite)
  library(DBI)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/mlb_v3/bayesian"
test_mode <- FALSE
seasons <- 2022:as.integer(format(Sys.Date(), "%Y"))
# Default half-life 3.0 seasons — MLB sabermetric Marcel-style weighting.
# Inf disables decay (uniform weighting across all rows).
decay_half_life <- 3.0

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--test") {
    test_mode <- TRUE
    i <- i + 1
  } else if (args[i] == "--seasons" && i < length(args)) {
    parts <- strsplit(args[i + 1], ":")[[1]]
    seasons <- as.integer(parts[1]):as.integer(parts[2])
    i <- i + 2
  } else if (args[i] == "--decay-half-life" && i < length(args)) {
    val <- args[i + 1]
    decay_half_life <- if (val %in% c("Inf", "inf")) Inf else as.numeric(val)
    i <- i + 2
  } else {
    i <- i + 1
  }
}

# Validate seasons are safe integers (prevent SQL injection)
stopifnot(all(!is.na(as.integer(seasons))))

cat(sprintf("Decay half-life: %s seasons\n",
    if (is.infinite(decay_half_life)) "Inf (uniform)" else format(decay_half_life)))

# --- Feature names for the Stan model ---
# These are the rolling features computed from game-level boxscores.
# All are diff features (home - away) for symmetry.
ROLLING_FEATURES <- c(
  "starter_era_diff",
  "starter_whip_diff",
  "starter_kbb_diff",
  "team_ops_diff",
  "bullpen_era_diff",
  "win_pct_diff",
  "rest_days_diff",
  "scoring_trend_diff"
)

# --- Rolling feature computation from game-level data ---
compute_rolling_features <- function(games, game_pitching, game_batting, window = 14) {
  # Compute point-in-time rolling stats for each game.
  # For each game, only uses data from BEFORE that game's date (no leakage).

  n <- nrow(games)
  features <- data.frame(matrix(NA_real_, nrow = n, ncol = length(ROLLING_FEATURES)))
  colnames(features) <- ROLLING_FEATURES

  cat(sprintf("  Computing rolling features (window=%d) for %d games...\n", window, n))

  for (i in seq_len(n)) {
    gdate <- games$game_date[i]
    home <- games$home_team[i]
    away <- games$away_team[i]
    home_starter <- games$home_starter_id[i]
    away_starter <- games$away_starter_id[i]
    season <- games$season[i]

    # Filter to games BEFORE this date in the same season
    prior_games <- games[games$game_date < gdate & games$season == season, ]
    prior_pitching <- game_pitching[game_pitching$game_date < gdate & game_pitching$season == season, ]
    prior_batting <- game_batting[game_batting$game_date < gdate & game_batting$season == season, ]

    # --- Starter rolling ERA (last `window` starts) ---
    home_sp <- prior_pitching[prior_pitching$player_id == home_starter & prior_pitching$is_starter == TRUE, ]
    away_sp <- prior_pitching[prior_pitching$player_id == away_starter & prior_pitching$is_starter == TRUE, ]

    home_sp <- tail(home_sp[order(home_sp$game_date), ], window)
    away_sp <- tail(away_sp[order(away_sp$game_date), ], window)

    home_era <- if (nrow(home_sp) >= 3 && sum(home_sp$ip) > 0) {
      sum(home_sp$earned_runs) / sum(home_sp$ip) * 9
    } else { NA_real_ }
    away_era <- if (nrow(away_sp) >= 3 && sum(away_sp$ip) > 0) {
      sum(away_sp$earned_runs) / sum(away_sp$ip) * 9
    } else { NA_real_ }

    # --- Starter rolling WHIP ---
    home_whip <- if (nrow(home_sp) >= 3 && sum(home_sp$ip) > 0) {
      (sum(home_sp$walks) + sum(home_sp$hits_allowed)) / sum(home_sp$ip)
    } else { NA_real_ }
    away_whip <- if (nrow(away_sp) >= 3 && sum(away_sp$ip) > 0) {
      (sum(away_sp$walks) + sum(away_sp$hits_allowed)) / sum(away_sp$ip)
    } else { NA_real_ }

    # --- Starter K-BB ratio ---
    home_kbb <- if (nrow(home_sp) >= 3 && sum(home_sp$walks) > 0) {
      sum(home_sp$strikeouts) / sum(home_sp$walks)
    } else { NA_real_ }
    away_kbb <- if (nrow(away_sp) >= 3 && sum(away_sp$walks) > 0) {
      sum(away_sp$strikeouts) / sum(away_sp$walks)
    } else { NA_real_ }

    # --- Team OPS (rolling batting) ---
    home_bat <- prior_batting[prior_batting$team == home, ]
    away_bat <- prior_batting[prior_batting$team == away, ]
    home_bat <- tail(home_bat[order(home_bat$game_date), ], window * 9)  # ~9 batters per game
    away_bat <- tail(away_bat[order(away_bat$game_date), ], window * 9)

    home_ops <- if (nrow(home_bat) >= 20 && sum(home_bat$ab) > 0 && sum(home_bat$pa) > 0) {
      obp <- (sum(home_bat$hits) + sum(home_bat$bb)) / sum(home_bat$pa)
      slg <- (sum(home_bat$hits) + sum(home_bat$hr) * 3) / sum(home_bat$ab)  # simplified
      obp + slg
    } else { NA_real_ }
    away_ops <- if (nrow(away_bat) >= 20 && sum(away_bat$ab) > 0 && sum(away_bat$pa) > 0) {
      obp <- (sum(away_bat$hits) + sum(away_bat$bb)) / sum(away_bat$pa)
      slg <- (sum(away_bat$hits) + sum(away_bat$hr) * 3) / sum(away_bat$ab)
      obp + slg
    } else { NA_real_ }

    # --- Bullpen ERA (non-starter pitching, last window games) ---
    home_bp <- prior_pitching[prior_pitching$team == home & prior_pitching$is_starter == FALSE, ]
    away_bp <- prior_pitching[prior_pitching$team == away & prior_pitching$is_starter == FALSE, ]
    home_bp <- tail(home_bp[order(home_bp$game_date), ], window * 3)
    away_bp <- tail(away_bp[order(away_bp$game_date), ], window * 3)

    home_bp_era <- if (nrow(home_bp) >= 5 && sum(home_bp$ip) > 0) {
      sum(home_bp$earned_runs) / sum(home_bp$ip) * 9
    } else { NA_real_ }
    away_bp_era <- if (nrow(away_bp) >= 5 && sum(away_bp$ip) > 0) {
      sum(away_bp$earned_runs) / sum(away_bp$ip) * 9
    } else { NA_real_ }

    # --- Win percentage (from prior game results) ---
    home_games <- prior_games[prior_games$home_team == home | prior_games$away_team == home, ]
    away_games <- prior_games[prior_games$home_team == away | prior_games$away_team == away, ]
    home_games <- tail(home_games[order(home_games$game_date), ], window * 2)
    away_games <- tail(away_games[order(away_games$game_date), ], window * 2)

    home_wins <- sum(
      (home_games$home_team == home & home_games$home_score > home_games$away_score) |
      (home_games$away_team == home & home_games$away_score > home_games$home_score)
    )
    away_wins <- sum(
      (away_games$home_team == away & away_games$home_score > away_games$away_score) |
      (away_games$away_team == away & away_games$away_score > away_games$home_score)
    )

    home_wpct <- if (nrow(home_games) >= 10) home_wins / nrow(home_games) else NA_real_
    away_wpct <- if (nrow(away_games) >= 10) away_wins / nrow(away_games) else NA_real_

    # --- Rest days ---
    home_last <- max(home_games$game_date[home_games$game_date < gdate], na.rm = TRUE)
    away_last <- max(away_games$game_date[away_games$game_date < gdate], na.rm = TRUE)
    home_rest <- if (is.finite(home_last)) as.numeric(gdate - home_last) else NA_real_
    away_rest <- if (is.finite(away_last)) as.numeric(gdate - away_last) else NA_real_

    # --- Scoring trend (avg runs last 7 games) ---
    home_recent <- tail(home_games[order(home_games$game_date), ], 7)
    away_recent <- tail(away_games[order(away_games$game_date), ], 7)

    home_rpg <- if (nrow(home_recent) >= 3) {
      sum(ifelse(home_recent$home_team == home, home_recent$home_score, home_recent$away_score)) / nrow(home_recent)
    } else { NA_real_ }
    away_rpg <- if (nrow(away_recent) >= 3) {
      sum(ifelse(away_recent$home_team == away, away_recent$home_score, away_recent$away_score)) / nrow(away_recent)
    } else { NA_real_ }

    # --- Compute diffs ---
    features$starter_era_diff[i]    <- if (!is.na(home_era) && !is.na(away_era)) away_era - home_era else NA_real_
    features$starter_whip_diff[i]   <- if (!is.na(home_whip) && !is.na(away_whip)) away_whip - home_whip else NA_real_
    features$starter_kbb_diff[i]    <- if (!is.na(home_kbb) && !is.na(away_kbb)) home_kbb - away_kbb else NA_real_
    features$team_ops_diff[i]       <- if (!is.na(home_ops) && !is.na(away_ops)) home_ops - away_ops else NA_real_
    features$bullpen_era_diff[i]    <- if (!is.na(home_bp_era) && !is.na(away_bp_era)) away_bp_era - home_bp_era else NA_real_
    features$win_pct_diff[i]        <- if (!is.na(home_wpct) && !is.na(away_wpct)) home_wpct - away_wpct else NA_real_
    features$rest_days_diff[i]      <- if (!is.na(home_rest) && !is.na(away_rest)) home_rest - away_rest else NA_real_
    features$scoring_trend_diff[i]  <- if (!is.na(home_rpg) && !is.na(away_rpg)) home_rpg - away_rpg else NA_real_

    if (i %% 500 == 0) {
      cat(sprintf("    Processed %d/%d games\n", i, n))
    }
  }

  return(features)
}

# --- Data loading from PostgreSQL ---
load_mlb_data <- function(seasons) {
  # Connection from env (DB_HOST/DB_PORT/DB_NAME/DB_USER), matching the rest of
  # the codebase. Defaults preserve the historical dev target (devdb01@5544) so
  # local runs are unchanged; on gmk the .env points these at prod, which is
  # where the boxscore tables live (the old hardcoded dev connection was why the
  # shipped artifact had to be trained in --test mode).
  db_host <- Sys.getenv("DB_HOST", "localhost")
  db_port <- as.integer(Sys.getenv("DB_PORT", "5544"))
  db_name <- Sys.getenv("DB_NAME", "devdb01")
  db_user <- Sys.getenv("DB_USER", "dro")
  db_password <- Sys.getenv("DB_PASSWORD", "")
  cat(sprintf("Connecting to PostgreSQL (%s:%d/%s)...\n", db_host, db_port, db_name))
  if (nchar(db_password) == 0) {
    stop("DB_PASSWORD environment variable not set")
  }
  con <- dbConnect(
    RPostgres::Postgres(),
    host = db_host,
    port = db_port,
    dbname = db_name,
    user = db_user,
    password = db_password
  )
  on.exit(dbDisconnect(con), add = TRUE)

  # Build parameterized placeholder list for season IN clause
  # seasons already validated as integers above
  season_placeholders <- paste(rep("$", length(seasons)), seq_along(seasons), sep = "", collapse = ",")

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
    ORDER BY season, game_date
  ", season_placeholders)
  games <- dbGetQuery(con, games_sql, params = as.list(as.integer(seasons)))
  cat(sprintf("  Games: %d rows\n", nrow(games)))

  # --- Fetch game-level pitching boxscores ---
  cat("  Fetching game-level pitching...\n")
  gp_sql <- sprintf("
    SELECT game_id, season, game_date, player_id, team, is_starter,
           ip, hits_allowed, runs_allowed, earned_runs, walks,
           strikeouts, hr_allowed, pitches_thrown
    FROM mlb_game_pitching
    WHERE season IN (%s)
    ORDER BY season, game_date
  ", season_placeholders)
  game_pitching <- dbGetQuery(con, gp_sql, params = as.list(as.integer(seasons)))
  cat(sprintf("  Game pitching: %d rows\n", nrow(game_pitching)))

  # --- Fetch game-level batting boxscores ---
  cat("  Fetching game-level batting...\n")
  gb_sql <- sprintf("
    SELECT game_id, season, game_date, player_id, team,
           ab, hits, hr, rbi, bb, so, pa
    FROM mlb_game_batting
    WHERE season IN (%s)
    ORDER BY season, game_date
  ", season_placeholders)
  game_batting <- dbGetQuery(con, gb_sql, params = as.list(as.integer(seasons)))
  cat(sprintf("  Game batting: %d rows\n", nrow(game_batting)))

  # --- Compute rolling features ---
  cat("  Computing rolling features...\n")
  features <- compute_rolling_features(games, game_pitching, game_batting, window = 14)

  # --- Build modeling DataFrame ---
  games$win <- as.integer(games$home_score > games$away_score)
  games$starter_home <- as.character(games$home_starter_id)
  games$starter_away <- as.character(games$away_starter_id)

  # Attach features
  for (fname in ROLLING_FEATURES) {
    games[[fname]] <- features[[fname]]
  }

  # Drop rows with NA features (early-season games without enough history)
  complete <- complete.cases(games[, ROLLING_FEATURES])
  n_dropped <- sum(!complete)
  games <- games[complete, ]
  cat(sprintf("  Dropped %d games with incomplete rolling features (early season)\n", n_dropped))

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

  pitchers <- as.character(500001:500060)

  K <- length(ROLLING_FEATURES)
  X <- matrix(rnorm(n * K, mean = 0, sd = 0.5), nrow = n, ncol = K)
  colnames(X) <- ROLLING_FEATURES

  home_team <- sample(teams, n, replace = TRUE)
  away_team <- sample(teams, n, replace = TRUE)
  starter_home <- sample(pitchers, n, replace = TRUE)
  starter_away <- sample(pitchers, n, replace = TRUE)

  team_effects <- setNames(rnorm(length(teams), 0, 0.3), teams)
  pitcher_effects <- setNames(rnorm(length(pitchers), 0, 0.5), pitchers)

  eta <- (
    0.15 +
    team_effects[home_team] - team_effects[away_team] +
    pitcher_effects[starter_home] - pitcher_effects[starter_away] +
    X %*% c(0.3, -0.2, 0.25, 0.4, 0.15, 0.5, 0.05, 0.2)
  )
  win <- rbinom(n, 1, plogis(as.numeric(eta)))

  df <- data.frame(
    win = win,
    home_team = home_team,
    away_team = away_team,
    starter_home = starter_home,
    starter_away = starter_away,
    # All synthetic rows treated as current-season so decay_weight=1.0
    # under any finite half-life (and the test path stays deterministic).
    season = as.integer(format(Sys.Date(), "%Y")),
    X,
    stringsAsFactors = FALSE
  )

  return(df)
}

# --- Prepare Stan data ---
prepare_stan_data <- function(data, decay_half_life = Inf) {
  # Integer-code random effect levels
  home_teams <- sort(unique(data$home_team))
  away_teams <- sort(unique(data$away_team))
  starters_home <- sort(unique(data$starter_home))
  starters_away <- sort(unique(data$starter_away))

  home_team_idx <- match(data$home_team, home_teams)
  away_team_idx <- match(data$away_team, away_teams)
  starter_home_idx <- match(data$starter_home, starters_home)
  starter_away_idx <- match(data$starter_away, starters_away)

  # Extract and standardize feature matrix
  X_raw <- as.matrix(data[, ROLLING_FEATURES])
  X_means <- colMeans(X_raw)
  X_sds <- apply(X_raw, 2, sd)
  X_sds[X_sds == 0] <- 1  # prevent division by zero

  X_std <- sweep(sweep(X_raw, 2, X_means), 2, X_sds, "/")

  # Per-observation exponential decay weights consumed by Stan's
  # `target += weights[n] * bernoulli_logit_lpmf(...)`. With Inf half-life
  # the weights are all 1.0 (uniform); the Stan model then reduces to the
  # ordinary unweighted bernoulli likelihood.
  current_season <- max(data$season)
  if (is.infinite(decay_half_life)) {
    weights <- rep(1.0, nrow(data))
  } else {
    weights <- 0.5 ^ ((current_season - data$season) / decay_half_life)
  }
  season_weights <- aggregate(weights, by = list(season = data$season), FUN = mean)
  cat("Per-season decay weights (top 5):\n")
  print(tail(season_weights[order(season_weights$season), ], 5))
  cat(sprintf("Effective sample size: %.0f of %d observations\n",
      sum(weights), nrow(data)))

  stan_data <- list(
    N = nrow(data),
    K = length(ROLLING_FEATURES),
    N_home_team = length(home_teams),
    N_away_team = length(away_teams),
    N_starter_home = length(starters_home),
    N_starter_away = length(starters_away),
    y = data$win,
    X = X_std,
    home_team = home_team_idx,
    away_team = away_team_idx,
    starter_home = starter_home_idx,
    starter_away = starter_away_idx,
    weights = weights,
    # Standardization metadata (for export un-standardization)
    X_means = X_means,
    X_sds = X_sds,
    # Level mappings (for export)
    home_team_levels = home_teams,
    away_team_levels = away_teams,
    starter_home_levels = starters_home,
    starter_away_levels = starters_away
  )

  return(stan_data)
}

# --- Model fitting with cmdstanr ---
fit_model <- function(stan_data) {
  # Locate Stan model file
  stan_file <- "src/sibyl/domains/mlb/bayesian/mlb_hierarchical.stan"

  if (!file.exists(stan_file)) {
    # Try relative to working directory
    stan_file <- file.path("src/sibyl/domains/mlb/bayesian", "mlb_hierarchical.stan")
  }

  if (!file.exists(stan_file)) {
    stop("Cannot find mlb_hierarchical.stan")
  }

  cat(sprintf("Compiling Stan model: %s\n", stan_file))
  model <- cmdstan_model(stan_file)

  cat("Fitting model (4 chains, 4000 iterations)...\n")
  cat("  With ~200 pitcher levels this may take 30-90 minutes.\n")
  cat(sprintf("  N=%d, K=%d, teams=%d+%d, pitchers=%d+%d\n",
              stan_data$N, stan_data$K,
              stan_data$N_home_team, stan_data$N_away_team,
              stan_data$N_starter_home, stan_data$N_starter_away))

  # Stan data list (only the data block fields)
  stan_data_list <- stan_data[c("N", "K", "N_home_team", "N_away_team",
                                 "N_starter_home", "N_starter_away",
                                 "y", "X", "home_team", "away_team",
                                 "starter_home", "starter_away",
                                 "weights")]

  fit <- model$sample(
    data = stan_data_list,
    chains = 4,
    parallel_chains = 4,
    iter_warmup = 2000,
    iter_sampling = 2000,
    adapt_delta = 0.97,
    max_treedepth = 14,
    seed = 42,
    refresh = 200
  )

  return(fit)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl MLB Bayesian Training (v3 — cmdstanr)\n")
cat("  Model: mlb_hierarchical.stan (non-centered)\n")
cat("  Features: 8 rolling diffs (leakage-free)\n")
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
cat(sprintf("  Features: %d rolling diffs\n", length(ROLLING_FEATURES)))
cat(sprintf("Output: %s\n\n", output_dir))

# Prepare Stan data (standardize features, integer-code levels, decay weights)
stan_data <- prepare_stan_data(data, decay_half_life = decay_half_life)

# Fit model
fit <- fit_model(stan_data)

# Diagnostics
cat("\n--- Diagnostics ---\n")
diag <- fit$diagnostic_summary()
cat(sprintf("  Divergences:        %s\n", paste(diag$num_divergent, collapse = ", ")))
cat(sprintf("  Max treedepth hits: %s\n", paste(diag$num_max_treedepth, collapse = ", ")))

draws <- fit$draws(format = "draws_df")
summ <- fit$summary()
rhat_vals <- summ$rhat[!is.na(summ$rhat)]
ess_vals <- summ$ess_bulk[!is.na(summ$ess_bulk)]

cat(sprintf("  Rhat max:        %.4f\n", max(rhat_vals)))
cat(sprintf("  Rhat mean:       %.4f\n", mean(rhat_vals)))
cat(sprintf("  ESS bulk min:    %.0f\n", min(ess_vals)))
cat(sprintf("  ESS bulk median: %.0f\n", median(ess_vals)))

total_divergences <- sum(diag$num_divergent)
total_treedepth <- sum(diag$num_max_treedepth)
total_samples <- 4 * 2000  # 4 chains x 2000 sampling iterations
treedepth_pct <- total_treedepth / total_samples * 100

cat(sprintf("  Total divergences:  %d\n", total_divergences))
cat(sprintf("  Treedepth sat:      %.1f%%\n", treedepth_pct))

if (total_divergences > 0) {
  cat("  WARNING: Non-zero divergences — consider increasing adapt_delta\n")
}
if (max(rhat_vals) > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max(rhat_vals), 4),
             "— not saving model artifact"))
}

# Export posterior (only after convergence check passes)
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
# Save CmdStan fit object
fit$save_object(file.path(output_dir, "cmdstan_mlb_fit.rds"))
cat(sprintf("Model saved to %s\n", file.path(output_dir, "cmdstan_mlb_fit.rds")))

# Try multiple paths to find export_posterior.R
export_script <- "src/sibyl/domains/mlb/bayesian/export_posterior.R"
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
export_mlb_posterior(fit, output_dir, ROLLING_FEATURES, stan_data)

cat("\nDone! Artifacts saved to: ", output_dir, "\n")
