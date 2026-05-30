#!/usr/bin/env Rscript
# Ingest head coach data from nflreadr schedules into coaching_staff table.
# Also backfills games.home_coach / games.away_coach for historical seasons.
#
# Usage:
#   Rscript ingest_coaching.R                          # Default 2009-current
#   Rscript ingest_coaching.R --seasons 2009,2010,...,2025
#   Rscript ingest_coaching.R --season 2024
#
# Environment variables:
#   DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD

suppressPackageStartupMessages({
  library(nflreadr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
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
  current_season <- if (mo >= 9) yr else yr - 1
  seasons <- 2009:current_season
}

cat("Ingesting coaching data for seasons:", paste(range(seasons), collapse = "-"), "\n")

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

# --- Load schedules ---
cat("Loading schedules from nflreadr...\n")
sched <- tryCatch(
  load_schedules(seasons = seasons),
  error = function(e) {
    cat(sprintf("ERROR loading schedules: %s\n", e$message))
    return(NULL)
  }
)

if (is.null(sched) || nrow(sched) == 0) {
  cat("No schedule data available. Exiting.\n")
  quit(status = 1)
}

cat(sprintf("Loaded %d games across %d seasons\n", nrow(sched), length(unique(sched$season))))

# --- Extract distinct (team, season, head_coach) pairs ---
home_coaches <- sched |>
  filter(!is.na(home_coach)) |>
  group_by(team = home_team, season) |>
  summarise(head_coach = first(home_coach), .groups = "drop")

away_coaches <- sched |>
  filter(!is.na(away_coach)) |>
  group_by(team = away_team, season) |>
  summarise(head_coach = first(away_coach), .groups = "drop")

coaching <- bind_rows(home_coaches, away_coaches) |>
  group_by(team, season) |>
  summarise(head_coach = first(head_coach), .groups = "drop") |>
  as.data.frame()

cat(sprintf("Found %d team-season coaching records\n", nrow(coaching)))

# --- Upsert into coaching_staff (one transaction per season) ---
total_inserted <- 0
for (yr in unique(coaching$season)) {
  season_rows <- coaching[coaching$season == yr, ]
  dbBegin(con)
  tryCatch({
    season_count <- 0
    for (i in seq_len(nrow(season_rows))) {
      row <- season_rows[i, ]
      dbExecute(con,
        "INSERT INTO coaching_staff (team, season, week, head_coach, updated_at)
         VALUES ($1, $2, NULL, $3, NOW())
         ON CONFLICT (team, season) WHERE week IS NULL
         DO UPDATE SET head_coach = EXCLUDED.head_coach, updated_at = NOW()",
        params = list(row$team, row$season, row$head_coach)
      )
      season_count <- season_count + 1
    }
    dbCommit(con)
    total_inserted <- total_inserted + season_count
    cat(sprintf("  Committed season %d: %d coaching_staff records\n", yr, season_count))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d coaching_staff: %s\n", yr, e$message))
  })
}

cat(sprintf("Upserted %d coaching_staff records\n", total_inserted))

# --- Backfill games.home_coach / games.away_coach ---
cat("Backfilling games.home_coach / games.away_coach...\n")

games_updated <- 0
for (yr in unique(sched$season)) {
  season_games <- sched |>
    filter(season == yr, !is.na(home_coach)) |>
    select(game_id, home_coach, away_coach)

  dbBegin(con)
  tryCatch({
    season_updated <- 0
    for (j in seq_len(nrow(season_games))) {
      g <- season_games[j, ]
      n <- dbExecute(con,
        "UPDATE games SET home_coach = $1, away_coach = $2
         WHERE game_id = $3 AND (home_coach IS NULL OR away_coach IS NULL)",
        params = list(g$home_coach, g$away_coach, g$game_id)
      )
      season_updated <- season_updated + n
    }
    dbCommit(con)
    games_updated <- games_updated + season_updated
    cat(sprintf("  Committed season %d: %d games updated with coaches\n", yr, season_updated))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d games backfill: %s\n", yr, e$message))
  })
}

cat(sprintf("Updated %d games with coach names\n", games_updated))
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
  sibyl_emit_telemetry(games_updated, source = "coaching")
}
