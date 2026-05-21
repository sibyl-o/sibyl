#!/usr/bin/env Rscript
# Train hierarchical Bayesian logistic model for NHL game outcomes.
#
# Model: win ~ (1|home_team) + (1|away_team) + (1|goalie_home) + (1|goalie_away)
#              + skater_features
#
# Goalie impact is critical in hockey -- the highest single-player impact in
# any team sport.  A starting goalie with 0.920 SV% vs 0.906 (league avg)
# saves ~1.3 additional goals per 60 shots, which is enormous in a sport
# where the average game has ~5.5 total goals.
#
# Data sources:
#   - nhl_games         (PostgreSQL localhost:5433/sibyl, override via DB_PORT/DB_NAME)
#   - nhl_goalie_stats  (PostgreSQL localhost:5433/sibyl, override via DB_PORT/DB_NAME)
#   - nhl_skater_stats  (PostgreSQL localhost:5433/sibyl, override via DB_PORT/DB_NAME)
#
# Usage:
#   Rscript train_nhl.R --output models/nhl_v2/bayesian
#   Rscript train_nhl.R --output models/nhl_bayesian_v2/bayesian --decay-half-life 2.0
#   Rscript train_nhl.R --decay-half-life Inf            # uniform weighting
#   Rscript train_nhl.R --test                            # smoke test (synthetic data)
#
# Decay weighting: per-observation `weights(decay_weight)` in the brms
# formula. Default 2y half-life matches FiveThirtyEight NHL Elo y-to-y
# carryover (~71% of prior season's strength). Inf disables decay.
#
# Dependencies:
#   install.packages(c("brms", "posterior", "jsonlite", "DBI", "RPostgres"))

suppressPackageStartupMessages({
  library(brms)
  library(posterior)
  library(jsonlite)
})

# --- Argument parsing ---
args <- commandArgs(trailingOnly = TRUE)
output_dir <- "models/nhl_v2/bayesian"
test_mode <- FALSE
# Default half-life 2.0 seasons — FiveThirtyEight NHL Elo y-to-y carryover.
# Inf disables decay (uniform weighting across all seasons).
decay_half_life <- 2.0

i <- 1
while (i <= length(args)) {
  if (args[i] == "--output" && i < length(args)) {
    output_dir <- args[i + 1]
    i <- i + 2
  } else if (args[i] == "--test") {
    test_mode <- TRUE
    i <- i + 1
  } else if (args[i] == "--decay-half-life" && i < length(args)) {
    val <- args[i + 1]
    decay_half_life <- if (val %in% c("Inf", "inf")) Inf else as.numeric(val)
    i <- i + 2
  } else {
    i <- i + 1
  }
}

cat(sprintf("Decay half-life: %s seasons\n",
    if (is.infinite(decay_half_life)) "Inf (uniform)" else format(decay_half_life)))

# --- Feature names (skater/team fixed effects matching NHLFeatureExtractor) ---
# These are the core skater-derived features used as fixed effects.
# Team and goalie effects are captured by the random intercepts.
FEATURE_NAMES <- c(
  "home_goals_per_game", "away_goals_per_game",
  "home_pp_pct", "away_pp_pct",
  "home_pk_pct", "away_pk_pct",
  "home_shots_per_game", "away_shots_per_game",
  "home_shooting_pct", "away_shooting_pct",
  "home_goals_against_per_game", "away_goals_against_per_game",
  "home_save_pct", "away_save_pct",
  "home_win_pct", "away_win_pct",
  "home_recent_form", "away_recent_form",
  "home_rest_days", "away_rest_days",
  "is_home_b2b", "is_away_b2b",
  "home_goal_diff_per_game", "away_goal_diff_per_game"
)

# --- Data loading from PostgreSQL ---
load_nhl_data <- function() {
  library(DBI)
  library(RPostgres)

  db_password <- Sys.getenv("DB_PASSWORD", "")
  if (nchar(db_password) == 0) {
    stop("DB_PASSWORD environment variable not set")
  }
  con <- dbConnect(
    Postgres(),
    host = Sys.getenv("DB_HOST", "localhost"),
    port = as.integer(Sys.getenv("DB_PORT", "5433")),
    dbname = Sys.getenv("DB_NAME", "sibyl"),
    user = Sys.getenv("DB_USER", "sibyl"),
    password = db_password
  )
  on.exit(dbDisconnect(con))

  cat("  Fetching games...\n")
  games <- dbGetQuery(con, "
    SELECT game_id, season, game_date, home_team, away_team,
           home_score, away_score, home_starter_id, away_starter_id,
           home_shots, away_shots
    FROM nhl_games
    WHERE game_state = 'OFF'
      AND game_type = 'R'
      AND home_score IS NOT NULL
      AND away_score IS NOT NULL
    ORDER BY game_date
  ")
  cat(sprintf("  Games: %d rows\n", nrow(games)))

  cat("  Fetching goalie stats...\n")
  goalies <- dbGetQuery(con, "
    SELECT season, player_id, team, games_played, games_started,
           wins, losses, save_pct, gaa, shutouts
    FROM nhl_goalie_stats
    WHERE games_started >= 5
  ")
  cat(sprintf("  Goalies: %d rows\n", nrow(goalies)))

  cat("  Fetching skater stats...\n")
  skaters <- dbGetQuery(con, "
    SELECT season, player_id, team, games_played, goals, assists,
           points, plus_minus, shots, shooting_pct, pp_goals
    FROM nhl_skater_stats
    WHERE games_played >= 10
  ")
  cat(sprintf("  Skaters: %d rows\n", nrow(skaters)))

  return(list(games = games, goalies = goalies, skaters = skaters))
}

# --- Build feature matrix from real data (point-in-time correct) ---
#
# For each game, compute all features using ONLY games completed before
# that game's date.  This prevents data leakage during training.
#
# Features derived from game-level data (no leakage):
#   goals_per_game, goals_against_per_game, shots_per_game, shooting_pct,
#   save_pct, win_pct, recent_form, rest_days, is_b2b, goal_diff_per_game
#
# Features from season-cumulative skater stats (minor leakage -- PP data
# not available at game level; PP% changes slowly so impact is small):
#   pp_pct, pk_pct
build_feature_matrix <- function(nhl_data) {
  games <- nhl_data$games
  skaters <- nhl_data$skaters

  # Prepare games
  games$game_date <- as.Date(games$game_date)
  games <- games[order(games$season, games$game_date), ]
  games$home_win <- as.integer(games$home_score > games$away_score)

  # Assign starting goalies -- if per-game starter IDs are missing,
  # use the team's primary starter (most games_started) that season
  if (all(is.na(games$home_starter_id))) {
    cat("  Per-game starter IDs not available, using season-primary goalies...\n")
    goalies <- nhl_data$goalies
    # Pre-allocate as integer to avoid logical coercion from all-NA columns
    games$home_starter_id <- as.integer(games$home_starter_id)
    games$away_starter_id <- as.integer(games$away_starter_id)
    for (i in seq_len(nrow(games))) {
      s <- games$season[i]
      ht <- games$home_team[i]
      at <- games$away_team[i]
      hg <- goalies[goalies$season == s & goalies$team == ht, ]
      ag <- goalies[goalies$season == s & goalies$team == at, ]
      if (nrow(hg) > 0) games$home_starter_id[i] <- as.integer(hg$player_id[which.max(hg$games_started)])
      if (nrow(ag) > 0) games$away_starter_id[i] <- as.integer(ag$player_id[which.max(ag$games_started)])
    }
  }

  # Set goalie columns AFTER assignment
  games$goalie_home <- as.character(games$home_starter_id)
  games$goalie_away <- as.character(games$away_starter_id)

  # Drop rows without starter info (needed for random effects)
  games <- games[!is.na(games$home_starter_id) & !is.na(games$away_starter_id), ]
  cat(sprintf("  Games with starters: %d rows\n", nrow(games)))

  n <- nrow(games)

  # Initialize feature columns
  for (fname in FEATURE_NAMES) {
    games[[fname]] <- NA_real_
  }

  # Precompute per-team PP stats from skaters (season-cumulative fallback)
  # PP% approximation: team_pp_goals / (max_gp * 3.5 PP opps/game)
  # NOTE: 3.5 PP opps/game is the NHL average (~2018-2025). This is an
  # approximation because per-game PP opportunities are not available in
  # the season-level skater stats. The true denominator varies by team
  # (range ~2.5-4.5/game). This introduces noise but is directionally
  # correct for ranking teams by PP efficiency.
  pp_lookup <- list()
  if (!is.null(skaters) && nrow(skaters) > 0) {
    for (s in unique(skaters$season)) {
      sk_s <- skaters[skaters$season == s, ]
      for (team in unique(sk_s$team)) {
        tk <- sk_s[sk_s$team == team, ]
        pp_goals <- sum(tk$pp_goals, na.rm = TRUE)
        max_gp <- max(tk$games_played, na.rm = TRUE)
        if (max_gp > 0) {
          pp_pct <- pp_goals / (max_gp * 3.5)
          pp_lookup[[paste(s, team, sep = "_")]] <- min(pp_pct, 1.0)
        }
      }
    }
  }

  cat("  Computing point-in-time features for", n, "games...\n")

  # Helper: compute team stats from prior games
  compute_team_stats <- function(prior, team) {
    h_mask <- prior$home_team == team
    a_mask <- prior$away_team == team
    h <- prior[h_mask, ]
    a <- prior[a_mask, ]
    ng <- nrow(h) + nrow(a)
    if (ng == 0) return(NULL)

    # Goals for/against
    gf <- sum(h$home_score) + sum(a$away_score)
    ga <- sum(h$away_score) + sum(a$home_score)
    gf_pg <- gf / ng
    ga_pg <- ga / ng

    # Shots for/against
    sf <- sum(h$home_shots, na.rm = TRUE) + sum(a$away_shots, na.rm = TRUE)
    sa <- sum(h$away_shots, na.rm = TRUE) + sum(a$home_shots, na.rm = TRUE)
    sf_pg <- sf / ng

    # Shooting % and save %
    sh_pct <- if (sf > 0) gf / sf else NA_real_
    sv_pct <- if (sa > 0) 1.0 - ga / sa else NA_real_

    # Win %
    wins <- sum(h$home_score > h$away_score) + sum(a$away_score > a$home_score)
    win_pct <- wins / ng

    # Goal diff per game
    gd_pg <- (gf - ga) / ng

    # Recent form (last 5 games)
    team_games <- rbind(h, a)
    team_games <- team_games[order(team_games$game_date), ]
    recent <- tail(team_games, 5)
    recent_wins <- sum(
      (recent$home_team == team & recent$home_score > recent$away_score) |
      (recent$away_team == team & recent$away_score > recent$home_score)
    )
    recent_form <- recent_wins / nrow(recent)

    # Rest days
    last_date <- max(team_games$game_date)

    list(
      gf_pg = gf_pg, ga_pg = ga_pg, sf_pg = sf_pg,
      sh_pct = sh_pct, sv_pct = sv_pct, win_pct = win_pct,
      gd_pg = gd_pg, recent_form = recent_form, last_date = last_date
    )
  }

  for (i in seq_len(n)) {
    row <- games[i, ]
    # Prior games: same season AND before this game's date
    prior <- games[games$season == row$season & games$game_date < row$game_date, ]

    for (side in c("home", "away")) {
      team <- row[[paste0(side, "_team")]]
      stats <- compute_team_stats(prior, team)
      if (is.null(stats)) next

      games[[paste0(side, "_goals_per_game")]][i] <- stats$gf_pg
      games[[paste0(side, "_goals_against_per_game")]][i] <- stats$ga_pg
      games[[paste0(side, "_shots_per_game")]][i] <- stats$sf_pg
      games[[paste0(side, "_shooting_pct")]][i] <- stats$sh_pct
      games[[paste0(side, "_save_pct")]][i] <- stats$sv_pct
      games[[paste0(side, "_win_pct")]][i] <- stats$win_pct
      games[[paste0(side, "_goal_diff_per_game")]][i] <- stats$gd_pg
      games[[paste0(side, "_recent_form")]][i] <- stats$recent_form

      # Rest days (capped at 7)
      rest <- as.numeric(difftime(row$game_date, stats$last_date, units = "days"))
      games[[paste0(side, "_rest_days")]][i] <- min(rest, 7)
      games[[paste0("is_", side, "_b2b")]][i] <- as.numeric(rest == 1)

      # PP% from season-cumulative skater stats (documented fallback)
      pp_key <- paste(row$season, team, sep = "_")
      pp_val <- pp_lookup[[pp_key]]
      games[[paste0(side, "_pp_pct")]][i] <- if (!is.null(pp_val)) pp_val else NA_real_

      # PK% proxy: 1.0 - (opponent_pp_rate * GA fraction)
      # Approximate: PK% ≈ 1.0 - (GA_per_game * 0.20 / 0.20)
      # Simplified: PK ≈ 1.0 - GA_per_game * 0.04 (scaled)
      # Better: use complement of opponent PP success
      games[[paste0(side, "_pk_pct")]][i] <- max(0.0, min(1.0, 1.0 - stats$ga_pg * 0.04))
    }

    if (i %% 500 == 0) {
      cat(sprintf("    Processed %d/%d games...\n", i, n))
    }
  }

  # Drop rows with no prior data (first game of each season for each team)
  complete_rows <- !is.na(games$home_goals_per_game) & !is.na(games$away_goals_per_game)
  games <- games[complete_rows, ]

  # Standardize features for MCMC convergence
  for (fname in FEATURE_NAMES) {
    col <- games[[fname]]
    col[is.na(col)] <- mean(col, na.rm = TRUE)
    mu <- mean(col, na.rm = TRUE)
    sd_val <- sd(col, na.rm = TRUE)
    if (!is.na(sd_val) && sd_val > 0) {
      games[[fname]] <- (col - mu) / sd_val
    } else {
      games[[fname]] <- 0.0
    }
  }

  feature_cols <- c(FEATURE_NAMES, "home_team", "away_team",
                    "goalie_home", "goalie_away", "home_win", "season")
  df <- games[, feature_cols, drop = FALSE]

  cat(sprintf("  Feature matrix: %d rows × %d features\n", nrow(df), length(FEATURE_NAMES)))
  cat(sprintf("  Home win rate: %.1f%%\n", mean(df$home_win) * 100))
  return(df)
}

# --- Synthetic data for smoke testing ---
generate_synthetic_data <- function(n = 500) {
  set.seed(42)

  # 32 NHL teams
  teams <- c(
    "ANA", "ARI", "BOS", "BUF", "CAR", "CBJ", "CGY", "CHI",
    "COL", "DAL", "DET", "EDM", "FLA", "LAK", "MIN", "MTL",
    "NJD", "NSH", "NYI", "NYR", "OTT", "PHI", "PIT", "SEA",
    "SJS", "STL", "TBL", "TOR", "VAN", "VGK", "WPG", "WSH"
  )
  # ~60 goalie IDs
  goalies <- as.character(8470000 + 1:60)

  P <- length(FEATURE_NAMES)
  X <- matrix(rnorm(n * P, sd = 0.5), nrow = n, ncol = P)
  colnames(X) <- FEATURE_NAMES

  home_team <- sample(teams, n, replace = TRUE)
  away_team <- sample(teams, n, replace = TRUE)
  goalie_home <- sample(goalies, n, replace = TRUE)
  goalie_away <- sample(goalies, n, replace = TRUE)

  # Team random effects (home ~0.15 advantage)
  team_re <- setNames(rnorm(length(teams), sd = 0.3), teams)
  goalie_re <- setNames(rnorm(length(goalies), sd = 0.25), goalies)

  # Generate outcomes
  eta <- 0.15 +  # home ice advantage
    X %*% rep(0.1, P) +
    team_re[home_team] - team_re[away_team] +
    goalie_re[goalie_home] - goalie_re[goalie_away]

  home_win <- rbinom(n, 1, plogis(eta))

  df <- as.data.frame(X)
  df$home_team <- home_team
  df$away_team <- away_team
  df$goalie_home <- goalie_home
  df$goalie_away <- goalie_away
  df$home_win <- home_win
  # All synthetic rows treated as current-season so decay_weight=1.0
  df$season <- as.integer(format(Sys.Date(), "%Y"))

  return(df)
}

# --- Model fitting via brms ---
fit_model <- function(df) {
  # Build the formula: fixed effects + 4 random intercept groups + per-obs
  # weights(decay_weight). brms passes the weight column to Stan's
  # `target += weight * bernoulli_logit_lpmf(...)` — equivalent to upweighting
  # recent rows in the joint likelihood without changing n_observations.
  fixed_rhs <- paste(FEATURE_NAMES, collapse = " + ")
  formula_str <- paste0(
    "home_win | weights(decay_weight) ~ ", fixed_rhs,
    " + (1 | home_team) + (1 | away_team)",
    " + (1 | goalie_home) + (1 | goalie_away)"
  )

  cat(sprintf("Formula: %s\n\n", formula_str))

  bf_formula <- bf(as.formula(formula_str), family = bernoulli())

  # Weakly informative priors
  model_priors <- c(
    prior(normal(0, 1), class = "Intercept"),
    prior(normal(0, 0.5), class = "b"),
    prior(exponential(2), class = "sd")
  )

  cat("Fitting brms model (4 chains, 2000 iterations)...\n")
  fit <- brm(
    bf_formula,
    data = df,
    prior = model_priors,
    chains = 4,
    cores = 4,
    iter = 2000,
    warmup = 1000,
    seed = 42,
    control = list(adapt_delta = 0.95, max_treedepth = 12),
    backend = "cmdstanr",
    silent = 0
  )

  return(fit)
}

# --- Export ---
export_posterior_from_fit <- function(fit, output_dir) {
  export_script <- "src/sibyl/domains/nhl/bayesian/export_posterior.R"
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
  export_nhl_posterior(fit, output_dir, FEATURE_NAMES)
}

# --- Main ---
cat(strrep("=", 60), "\n")
cat("Sibyl NHL Bayesian Training (Hierarchical with Goalie Effects)\n")
cat(strrep("=", 60), "\n\n")

if (test_mode) {
  cat("Running in TEST mode with synthetic data\n\n")
  df <- generate_synthetic_data(n = 300)
} else {
  cat("Loading NHL data from PostgreSQL...\n")
  nhl_data <- load_nhl_data()
  cat("Building point-in-time feature matrix...\n")
  df <- build_feature_matrix(nhl_data)
}

cat(sprintf("\nData: N=%d, P=%d features, 4 random-effect groups\n",
            nrow(df), length(FEATURE_NAMES)))
cat(sprintf("  Teams: %d unique home, %d unique away\n",
            length(unique(df$home_team)), length(unique(df$away_team))))
cat(sprintf("  Goalies: %d unique home, %d unique away\n",
            length(unique(df$goalie_home)), length(unique(df$goalie_away))))
cat(sprintf("Output: %s\n\n", output_dir))

# Per-observation exponential decay weights. Current season = 1.0;
# older seasons decay as 0.5^((current - season) / half_life). Effective
# when training on multi-season backfills so team + goalie random effects
# reflect recent rosters rather than averaging across 15+ years of
# league evolution.
current_season <- max(df$season)
if (is.infinite(decay_half_life)) {
  df$decay_weight <- 1.0
} else {
  df$decay_weight <- 0.5 ^ ((current_season - df$season) / decay_half_life)
}
season_weights <- aggregate(decay_weight ~ season, data = df, FUN = mean)
cat("Per-season decay weights (top 5):\n")
print(tail(season_weights[order(season_weights$season), ], 5))
cat(sprintf("Effective sample size: %.0f of %d observations\n",
    sum(df$decay_weight), nrow(df)))

# Fit model
fit <- fit_model(df)

# Diagnostics
cat("\n--- Model Summary ---\n")
print(summary(fit))

# Check convergence before saving
rhat_vals <- rhat(fit)
max_rhat <- max(rhat_vals, na.rm = TRUE)
cat(sprintf("\nMax Rhat: %.4f (should be < 1.01)\n", max_rhat))

if (max_rhat > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max_rhat, 4),
             "— not saving model artifact"))
}

# Save model (only after convergence check passes)
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
saveRDS(fit, file.path(output_dir, "brms_nhl_fit.rds"))
cat(sprintf("Model saved to %s\n", file.path(output_dir, "brms_nhl_fit.rds")))

# Export
export_posterior_from_fit(fit, output_dir)

cat("\nDone! Artifact saved to: ", output_dir, "\n")
