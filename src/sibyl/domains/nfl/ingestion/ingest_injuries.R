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
  port     = as.integer(Sys.getenv("DB_PORT", "5544")),
  dbname   = Sys.getenv("DB_NAME", "devdb01"),
  user     = Sys.getenv("DB_USER", "dro"),
  password = Sys.getenv("DB_PASSWORD", "sicillionbillions")
)
on.exit(dbDisconnect(con))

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

  # Aggregate to team-level injury load per week
  team_injuries <- injuries |>
    filter(!is.na(game_type)) |>
    group_by(team, season, week) |>
    summarise(
      total_injuries         = n(),
      injury_severity_index  = sum(case_when(
        report_status == "Out" ~ 3.0,
        report_status == "Doubtful" ~ 2.0,
        report_status == "Questionable" ~ 1.0,
        TRUE ~ 0.5
      ), na.rm = TRUE),
      qb_out            = any(report_status == "Out" & position == "QB", na.rm = TRUE),
      key_position_out  = sum(report_status == "Out" & position %in% c("QB", "WR", "RB", "TE", "LT", "RT"), na.rm = TRUE),
      starter_injuries  = sum(report_status %in% c("Out", "Doubtful"), na.rm = TRUE),
      .groups = "drop"
    ) |>
    as.data.frame()

  # Upsert
  dbExecute(con, sprintf("DELETE FROM team_injury_load WHERE season = %d", yr))
  if (nrow(team_injuries) > 0) {
    dbWriteTable(con, "team_injury_load", team_injuries, append = TRUE, row.names = FALSE)
  }
  cat(sprintf("  -> %d team-week injury records for %d\n", nrow(team_injuries), yr))
}

cat("Done.\n")
