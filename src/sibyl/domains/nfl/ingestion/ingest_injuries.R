#!/usr/bin/env Rscript
# Ingest NFL injury reports from nflreadr.
#
# Usage:
#   Rscript ingest_injuries.R
#   Rscript ingest_injuries.R --seasons 2022,2023,2024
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
  seasons <- if (mo >= 9) yr else yr - 1
}

cat("Ingesting injury reports for seasons:", paste(seasons, collapse = ", "), "\n")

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

run_rows <- 0L # roadmap B0: rows written THIS run (telemetry)

for (yr in seasons) {
  cat(sprintf("Loading %d injuries...\n", yr))

  injuries <- tryCatch(
    nflreadr::load_injuries(seasons = yr),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d: %s\n", yr, e$message))
      return(NULL)
    }
  )
  if (is.null(injuries)) next

  # Aggregate to team-level injury load per week.
  # Must match actual DB schema for team_injury_load:
  #   season, week, team, total_injuries, players_out, players_questionable,
  #   players_doubtful, key_position_out (BOOLEAN), qb_out (BOOLEAN),
  #   oline_injuries, injury_severity_index
  team_injuries <- injuries |>
    filter(!is.na(game_type)) |>
    group_by(season = as.integer(season), week = as.integer(week), team) |>
    summarise(
      total_injuries        = n(),
      players_out           = sum(report_status == "Out", na.rm = TRUE),
      players_questionable  = sum(report_status == "Questionable", na.rm = TRUE),
      players_doubtful      = sum(report_status == "Doubtful", na.rm = TRUE),
      key_position_out      = any(
        report_status == "Out" &
        position %in% c("QB", "WR", "RB", "TE", "LT", "RT"),
        na.rm = TRUE
      ),
      qb_out                = any(
        report_status == "Out" & position == "QB",
        na.rm = TRUE
      ),
      oline_injuries        = sum(
        report_status %in% c("Out", "Doubtful", "Questionable") &
        position %in% c("LT", "LG", "C", "RG", "RT", "OL", "OT", "OG", "T", "G"),
        na.rm = TRUE
      ),
      injury_severity_index = sum(case_when(
        report_status == "Out" ~ 3.0,
        report_status == "Doubtful" ~ 2.0,
        report_status == "Questionable" ~ 1.0,
        TRUE ~ 0.5
      ), na.rm = TRUE),
      .groups = "drop"
    ) |>
    # Ensure correct types
    mutate(
      players_out          = as.integer(players_out),
      players_questionable = as.integer(players_questionable),
      players_doubtful     = as.integer(players_doubtful),
      key_position_out     = as.logical(key_position_out),
      qb_out               = as.logical(qb_out),
      oline_injuries       = as.integer(oline_injuries)
    ) |>
    as.data.frame()

  # Upsert
  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM team_injury_load WHERE season = %d", yr))
    if (nrow(team_injuries) > 0) {
      dbWriteTable(con, "team_injury_load", team_injuries, append = TRUE, row.names = FALSE)
    }
    dbCommit(con)
    run_rows <- run_rows + nrow(team_injuries) # roadmap B0 (assignment lands in script scope)
    cat(sprintf("  Committed season %d: %d team-week injury records\n", yr, nrow(team_injuries)))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

cat("Done.\n")

# roadmap B0: emit per-run row count so `sibyl ingest` can detect a silent
# 0-row run (NULL fetch -> exit 0). No-op unless SIBYL_TELEMETRY_FILE is set.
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
  sibyl_emit_telemetry(run_rows, source = "injuries")
}
