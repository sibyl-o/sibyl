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

# Non-destructive season replace (2026-08-01 data-loss postmortem). This script
# is the DANGEROUS one: `games` is the parent table, and schema.sql declares
# `plays.game_id REFERENCES games(game_id) ON DELETE CASCADE` (with
# `participation` cascading off `plays`), so a DELETE here silently takes ~50k
# plays with it. Fail-closed: stop rather than fall back to a raw DELETE.
local({
  a <- commandArgs(trailingOnly = FALSE)
  fa <- sub("^--file=", "", a[grep("^--file=", a)][1])
  d <- if (!is.na(fa) && nzchar(fa)) dirname(fa) else "."
  p <- file.path(d, "_safe_replace.R")
  if (!file.exists(p)) stop(sprintf("required helper not found: %s", p))
  source(p, local = FALSE)
})

# Load .env if DB_PASSWORD not already set
local({
  for (d in c(".", "..", "../..", "../../..", "../../../..")) {
    f <- file.path(d, ".env")
    if (file.exists(f)) {
      for (ln in readLines(f, warn = FALSE)) {
        if (grepl("^[A-Z_]+=", ln)) {
          kv <- regmatches(ln, regexec("^([A-Z_]+)=(.*)", ln))[[1]]
          if (length(kv) == 3 && Sys.getenv(kv[2], "") == "")
            do.call(Sys.setenv, setNames(list(kv[3]), kv[2]))
        }
      }
      break
    }
  }
})

# --- Parse arguments ---
args <- commandArgs(trailingOnly = TRUE)
seasons <- NULL

# Accept BOTH --seasons "a,b,c" (the flag the CLI's plural option passes) and
# --season N — mirrors ingest_injuries.R. The old parser only knew --season, so
# `sibyl ingest nfl schedule --seasons 2026` SILENTLY fell through to the default
# (observed live 2026-07-15: the flag was accepted upstream and dropped here).
for (i in seq_along(args)) {
  if (args[i] == "--seasons" && i < length(args)) {
    seasons <- as.integer(strsplit(args[i + 1], ",")[[1]])
  }
  if (args[i] == "--season" && i < length(args)) {
    seasons <- as.integer(args[i + 1])
  }
}

if (is.null(seasons)) {
  yr <- as.integer(format(Sys.Date(), "%Y"))
  mo <- as.integer(format(Sys.Date(), "%m"))
  seasons <- if (mo >= 9) yr else yr - 1
}

cat("Ingesting schedule and results for seasons:", paste(seasons, collapse = ", "), "\n")

# --- Database connection ---
con <- dbConnect(
  RPostgres::Postgres(),
  host     = Sys.getenv("DB_HOST", "localhost"),
  port     = as.integer(Sys.getenv("DB_PORT", "5433")),
  dbname   = Sys.getenv("DB_NAME", "sibyl"),
  user     = Sys.getenv("DB_USER", "dro"),
  password = {
    p <- Sys.getenv("DB_PASSWORD", "")
    if (nchar(p) == 0) stop("DB_PASSWORD environment variable is required")
    p
  }
)
on.exit(dbDisconnect(con))

total_completed <- 0
total_upcoming  <- 0
for (season in seasons) {

# --- Load schedules ---
cat("Loading schedules from nflreadr...\n")
schedules <- tryCatch(
  nflreadr::load_schedules(seasons = season),
  error = function(e) {
    cat(sprintf("  WARNING: Could not load %d schedules: %s\n", season, conditionMessage(e)))
    NULL
  }
)

# A 0-row frame is not NULL. nflreadr returns one for a season whose schedule
# has not been published yet, and the old code walked straight into
# `DELETE FROM games` + a 0-row insert — cascade-wiping the season's plays and
# participation and committing cleanly. Guard on the row count, and skip BEFORE
# the delete rather than after it.
if (is.null(schedules) || nrow(schedules) == 0) {
  cat(sprintf("  WARNING: %d returned 0 schedule rows — skipping (stored games left intact)\n",
              season))
  next
}

# Transform to match actual DB schema exactly.
# NOTE: DB has no 'result', 'total', 'weather_temperature', 'weather_wind_speed' columns.
# NOTE: overtime is INTEGER in DB (0/1), not boolean.
# NOTE: gameday → kickoff, spread_line → spread_close, total_line → total_close.
games <- schedules |>
  transmute(
    game_id,
    season           = as.integer(season),
    week             = as.integer(week),
    home_team,
    away_team,
    kickoff          = as.POSIXct(paste(gameday, gametime), format = "%Y-%m-%d %H:%M",
                                  tz = "America/New_York"),

    # Venue
    stadium,
    stadium_id,
    roof,
    surface,

    # Betting lines (closing)
    spread_close     = as.numeric(spread_line),
    total_close      = as.numeric(total_line),
    home_moneyline   = as.numeric(home_moneyline),
    away_moneyline   = as.numeric(away_moneyline),
    home_spread_odds = as.numeric(home_spread_odds),
    away_spread_odds = as.numeric(away_spread_odds),
    over_odds        = as.numeric(over_odds),
    under_odds       = as.numeric(under_odds),

    # Scores
    home_score       = as.integer(home_score),
    away_score       = as.integer(away_score),

    # Rest days
    away_rest        = as.integer(away_rest),
    home_rest        = as.integer(home_rest),

    # QBs
    away_qb_id,
    home_qb_id,
    away_qb_name,
    home_qb_name,

    # Coaches
    away_coach,
    home_coach,
    referee,

    # Game metadata
    game_type,
    overtime         = as.integer(overtime)
  ) |>
  as.data.frame()

# Idempotent replace: delete season then reinsert, in one transaction, behind
# the empty-fetch and implausible-shrink guards (see _safe_replace.R).
.res <- sibyl_safe_replace_season(
  con        = con,
  table      = "games",
  delete_sql = sprintf("DELETE FROM games WHERE season = %d", season),
  new_data   = games,
  count_sql  = sprintf("SELECT COUNT(*) FROM games WHERE season = %d", season),
  label      = sprintf("games season %d", season)
)

if (.res$status != "ok") {
  cat(sprintf("  Season %d NOT replaced (%s) — stored games/plays untouched\n",
              season, .res$status))
  next
}

# --- Summary ---
completed <- sum(!is.na(games$home_score))
upcoming  <- sum(is.na(games$home_score))
cat(sprintf("  Completed: %d | Upcoming: %d\n", completed, upcoming))
total_completed <- total_completed + completed
total_upcoming  <- total_upcoming + upcoming

}  # end for (season in seasons)
cat("Done.\n")

# roadmap B0: emit ingest telemetry so the Python caller (sibyl ingest) can
# detect a silent 0-row run (NULL fetch -> exit 0). No-op unless
# SIBYL_TELEMETRY_FILE is set. Helper resolved relative to THIS script.
.sibyl_tel <- local({
  a <- commandArgs(trailingOnly = FALSE)
  fa <- sub("^--file=", "", a[grep("^--file=", a)][1])
  if (!is.na(fa) && nzchar(fa)) {
    file.path(dirname(fa), "..", "..", "_shared", "r_telemetry.R")
  } else {
    ""
  }
})
if (nzchar(.sibyl_tel) && file.exists(.sibyl_tel)) source(.sibyl_tel)
if (exists("sibyl_emit_telemetry")) {
  sibyl_emit_telemetry(total_completed + total_upcoming, source = "schedule")
}
