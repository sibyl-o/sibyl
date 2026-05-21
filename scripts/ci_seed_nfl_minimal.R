#!/usr/bin/env Rscript
# Minimal NFL seed for CI integration tests (A1a, v1.0 GA).
#
# Background: 3 of the 12 integration tests deselected in ci.yml depend on
# populated `games` + `rosters_weekly` tables (test_futures, test_nfl_features,
# test_training; test_temporal_safety + test_nfl_pipeline also). The full
# nflfastR ingestion takes ~10 min and writes ~500K rows — too heavy for
# every PR. This script seeds ONE season into the CI's throwaway postgres so
# the deselected tests can collect + assert without hitting a fresh-empty DB.
#
# Wired into the `integration:` job in ci.yml as a pre-pytest step. Gated by
# `R --version` so the step is a no-op if R isn't on the runner.
#
# Idempotent: re-running re-truncates the season and reinserts. Matches the
# DELETE-then-INSERT pattern in `ingest_current_season.R` and friends.
#
# Usage:
#   Rscript scripts/ci_seed_nfl_minimal.R [--season 2024]
#
# Required env (from the integration job):
#   DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD

suppressPackageStartupMessages({
  library(nflreadr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# Parse --season. Default: 2024 (latest fully-complete season as of 2026-05).
args <- commandArgs(trailingOnly = TRUE)
season <- 2024L
for (i in seq_along(args)) {
  if (args[i] == "--season" && i < length(args)) {
    season <- as.integer(args[i + 1])
  }
}
cat(sprintf("ci_seed_nfl_minimal: seeding season %d\n", season))

# Connect — using the CI service container's env. Fail fast if any required
# var is missing so the CI step error is actionable.
required <- c("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD")
missing  <- required[Sys.getenv(required, "") == ""]
if (length(missing) > 0) {
  stop(sprintf("Required env missing: %s", paste(missing, collapse = ", ")))
}

con <- dbConnect(
  RPostgres::Postgres(),
  host     = Sys.getenv("DB_HOST"),
  port     = as.integer(Sys.getenv("DB_PORT")),
  dbname   = Sys.getenv("DB_NAME"),
  user     = Sys.getenv("DB_USER"),
  password = Sys.getenv("DB_PASSWORD")
)
on.exit(dbDisconnect(con))

# ─── 1. games ──────────────────────────────────────────────────────────────
cat("  loading schedules...\n")
schedules <- nflreadr::load_schedules(seasons = season)

games <- schedules |>
  transmute(
    game_id,
    season           = as.integer(season),
    week             = as.integer(week),
    home_team,
    away_team,
    kickoff          = as.POSIXct(paste(gameday, gametime),
                                  format = "%Y-%m-%d %H:%M",
                                  tz = "America/New_York"),
    stadium,
    stadium_id,
    roof,
    surface,
    spread_close     = as.numeric(spread_line),
    total_close      = as.numeric(total_line),
    home_moneyline   = as.numeric(home_moneyline),
    away_moneyline   = as.numeric(away_moneyline),
    home_spread_odds = as.numeric(home_spread_odds),
    away_spread_odds = as.numeric(away_spread_odds),
    over_odds        = as.numeric(over_odds),
    under_odds       = as.numeric(under_odds),
    home_score       = as.integer(home_score),
    away_score       = as.integer(away_score),
    away_rest        = as.integer(away_rest),
    home_rest        = as.integer(home_rest),
    away_qb_id,
    home_qb_id,
    away_qb_name,
    home_qb_name,
    away_coach,
    home_coach,
    referee,
    game_type,
    overtime         = as.integer(overtime)
  ) |>
  as.data.frame()

dbBegin(con)
tryCatch({
  dbExecute(con, sprintf("DELETE FROM games WHERE season = %d", season))
  dbWriteTable(con, "games", games, append = TRUE, row.names = FALSE)
  dbCommit(con)
  cat(sprintf("    games: %d rows\n", nrow(games)))
}, error = function(e) {
  dbRollback(con)
  cat(sprintf("    ERROR games: %s\n", e$message))
  stop(e)
})

# ─── 2. rosters_weekly ─────────────────────────────────────────────────────
# Used by NFLFeatureExtractor for per-game roster + injury lookups.
# Smaller than full PBP — load_rosters_weekly returns ~85K rows for one
# season (32 teams × ~18 weeks × ~150 active players), which is fine.
cat("  loading rosters_weekly...\n")
rosters <- nflreadr::load_rosters_weekly(seasons = season)

# Filter NULL gsis_id rows — nflreadr returns practice-squad / development
# players (e.g. 2024 IND OL Jack Wilson) with NULL gsis_id, which violates
# the rosters_weekly NOT NULL constraint and aborts the entire COPY,
# blocking every downstream integration test. Production ingest_bulk.R:161
# applies the same filter; this brings the CI seed to parity.
n_before <- nrow(rosters)
rosters <- rosters[!is.na(rosters$gsis_id), ]
n_dropped <- n_before - nrow(rosters)
if (n_dropped > 0) {
  cat(sprintf("    dropped %d rosters_weekly rows with NULL gsis_id\n", n_dropped))
}

# Schema mapping — the table column names follow nflreadr's naming where
# possible. dbWriteTable will reject mismatched columns; rely on the table's
# CREATE TABLE schema to enforce + use append=TRUE only after DELETE.
dbBegin(con)
tryCatch({
  dbExecute(con, sprintf("DELETE FROM rosters_weekly WHERE season = %d", season))
  dbWriteTable(con, "rosters_weekly", as.data.frame(rosters),
               append = TRUE, row.names = FALSE)
  dbCommit(con)
  cat(sprintf("    rosters_weekly: %d rows\n", nrow(rosters)))
}, error = function(e) {
  dbRollback(con)
  cat(sprintf("    ERROR rosters_weekly: %s\n", e$message))
  # Non-fatal — some tests only need games. Continue.
})

cat("ci_seed_nfl_minimal: done\n")
