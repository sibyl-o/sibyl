#!/usr/bin/env Rscript
# Ingest NFL play-by-play data from nflfastR into PostgreSQL.
#
# Usage:
#   Rscript ingest_pbp.R --season 2024
#   Rscript ingest_pbp.R --seasons 2022,2023,2024
#
# Environment variables:
#   DB_HOST     (default: localhost)
#   DB_PORT     (default: 5544)
#   DB_NAME     (default: devdb01)
#   DB_USER     (default: dro)
#   DB_PASSWORD (default: sicillionbillions)

suppressPackageStartupMessages({
  library(nflfastR)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# --- Parse arguments ---
args <- commandArgs(trailingOnly = TRUE)
seasons <- NULL

for (i in seq_along(args)) {
  if (args[i] == "--season" && i < length(args)) {
    seasons <- as.integer(args[i + 1])
  }
  if (args[i] == "--seasons" && i < length(args)) {
    seasons <- as.integer(strsplit(args[i + 1], ",")[[1]])
  }
}

if (is.null(seasons)) {
  # Default: current NFL season
  yr <- as.integer(format(Sys.Date(), "%Y"))
  mo <- as.integer(format(Sys.Date(), "%m"))
  seasons <- if (mo >= 9) yr else yr - 1
}

cat("Ingesting play-by-play for seasons:", paste(seasons, collapse = ", "), "\n")

# --- Database connection ---
con <- dbConnect(
  RPostgres::Postgres(),
  host     = Sys.getenv("DB_HOST", "localhost"),
  port     = as.integer(Sys.getenv("DB_PORT", "5544")),
  dbname   = Sys.getenv("DB_NAME", "devdb01"),
  user     = Sys.getenv("DB_USER", "dro"),
  password = Sys.getenv("DB_PASSWORD", "sicillionbillions")
)
on.exit(dbDisconnect(con))

for (yr in seasons) {
  cat(sprintf("Loading %d play-by-play...\n", yr))

  pbp_raw <- tryCatch(
    nflfastR::load_pbp(yr),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d: %s\n", yr, e$message))
      return(NULL)
    }
  )
  if (is.null(pbp_raw)) next

  pbp_clean <- pbp_raw |>
    transmute(
      play_id    = as.integer(play_id),
      game_id,
      season     = as.integer(season),
      week       = as.integer(week),
      posteam,
      defteam,
      play_type,
      quarter_seconds_remaining = as.integer(quarter_seconds_remaining),
      half_seconds_remaining    = as.integer(half_seconds_remaining),
      game_seconds_remaining    = as.integer(game_seconds_remaining),
      qtr        = as.integer(qtr),
      down       = as.integer(down),
      ydstogo    = as.integer(ydstogo),
      yardline_100 = as.integer(yardline_100),
      yards_gained = as.integer(yards_gained),
      epa,
      wpa,
      success    = as.integer(success),
      first_down = as.integer(first_down_rush | first_down_pass | first_down_penalty),
      pass       = as.integer(pass),
      rush       = as.integer(rush),
      interception = as.integer(interception),
      fumble     = as.integer(fumble),
      fumble_lost = as.integer(fumble_lost),
      sack       = as.integer(sack),
      penalty    = as.integer(penalty),
      penalty_yards = as.integer(penalty_yards),
      air_yards,
      yards_after_catch,
      pass_length,
      pass_location,
      run_location,
      run_gap,
      score_differential = as.integer(score_differential),
      no_huddle  = as.integer(no_huddle),
      shotgun    = as.integer(shotgun),
      qb_hit     = as.integer(qb_hit),
      touchdown  = as.integer(touchdown),
      field_goal_attempt = as.integer(field_goal_attempt),
      field_goal_result,
      passer_player_id  = passer_player_id,
      rusher_player_id  = rusher_player_id,
      receiver_player_id = receiver_player_id
    ) |>
    as.data.frame()

  # Delete existing season data then insert (upsert pattern)
  dbExecute(con, sprintf("DELETE FROM plays WHERE season = %d", yr))
  dbWriteTable(con, "plays", pbp_clean, append = TRUE, row.names = FALSE)
  cat(sprintf("  -> %s plays inserted for %d\n", format(nrow(pbp_clean), big.mark = ","), yr))
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM plays")[[1]])
cat(sprintf("\nDone. Total plays in database: %s\n", format(total, big.mark = ",")))
