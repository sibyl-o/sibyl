#!/usr/bin/env Rscript
# Ingest current NFL season schedules and game results.
#
# Usage:
#   Rscript ingest_current_season.R
#   Rscript ingest_current_season.R --season 2025
#
# Environment variables:
#   DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD

suppressPackageStartupMessages({
  library(nflreadr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# --- Parse arguments ---
args <- commandArgs(trailingOnly = TRUE)
season <- NULL

for (i in seq_along(args)) {
  if (args[i] == "--season" && i < length(args)) {
    season <- as.integer(args[i + 1])
  }
}

if (is.null(season)) {
  yr <- as.integer(format(Sys.Date(), "%Y"))
  mo <- as.integer(format(Sys.Date(), "%m"))
  season <- if (mo >= 9) yr else yr - 1
}

cat(sprintf("Ingesting schedule and results for %d season\n", season))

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

# --- Load schedules ---
cat("Loading schedules from nflreadr...\n")
schedules <- nflreadr::load_schedules(seasons = season)

games <- schedules |>
  transmute(
    game_id,
    season     = as.integer(season),
    week       = as.integer(week),
    game_type,
    home_team,
    away_team,
    kickoff    = gameday,
    home_score = as.integer(home_score),
    away_score = as.integer(away_score),
    spread_close = spread_line,
    total_close  = total_line,
    home_moneyline = as.integer(home_moneyline),
    away_moneyline = as.integer(away_moneyline),
    result     = as.numeric(result),
    total      = as.numeric(total),
    overtime   = as.logical(overtime),
    stadium,
    weather_temperature = as.numeric(temp),
    weather_wind_speed  = as.numeric(wind),
    roof,
    surface
  ) |>
  as.data.frame()

# Upsert: delete season then reinsert
dbExecute(con, sprintf("DELETE FROM games WHERE season = %d", season))
dbWriteTable(con, "games", games, append = TRUE, row.names = FALSE)
cat(sprintf("  -> %d games inserted for %d season\n", nrow(games), season))

# --- Summary ---
completed <- sum(!is.na(games$home_score))
upcoming  <- sum(is.na(games$home_score))
cat(sprintf("  Completed: %d | Upcoming: %d\n", completed, upcoming))
cat("Done.\n")
