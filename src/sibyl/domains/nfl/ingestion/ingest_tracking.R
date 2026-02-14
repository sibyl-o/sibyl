#!/usr/bin/env Rscript
# Ingest NFL NextGen Stats (passing, rushing, receiving) from nflreadr.
#
# Usage:
#   Rscript ingest_tracking.R
#   Rscript ingest_tracking.R --seasons 2022,2023,2024
#
# Note: NextGen Stats only available from 2016 onwards.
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

# NextGen only available from 2016
seasons <- seasons[seasons >= 2016]
if (length(seasons) == 0) {
  cat("No valid seasons (NextGen data available from 2016+)\n")
  quit(status = 0)
}

cat("Ingesting NextGen Stats for seasons:", paste(seasons, collapse = ", "), "\n")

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

stat_types <- c("passing", "rushing", "receiving")

for (stat_type in stat_types) {
  table_name <- paste0("nextgen_", stat_type)
  cat(sprintf("\n--- %s ---\n", table_name))

  for (yr in seasons) {
    cat(sprintf("  Loading %d %s...\n", yr, stat_type))

    ngs <- tryCatch(
      nflreadr::load_nextgen_stats(seasons = yr, stat_type = stat_type),
      error = function(e) {
        cat(sprintf("    WARNING: Could not load %d %s: %s\n", yr, stat_type, e$message))
        return(NULL)
      }
    )
    if (is.null(ngs) || nrow(ngs) == 0) next

    # Filter to weekly data (exclude season averages)
    ngs_weekly <- ngs |>
      filter(week > 0) |>
      as.data.frame()

    if (nrow(ngs_weekly) == 0) next

    # Upsert: delete season from this table then insert
    dbExecute(con, sprintf("DELETE FROM %s WHERE season = %d", table_name, yr))
    dbWriteTable(con, table_name, ngs_weekly, append = TRUE, row.names = FALSE)
    cat(sprintf("    -> %d records for %d\n", nrow(ngs_weekly), yr))
  }
}

cat("\nDone.\n")
