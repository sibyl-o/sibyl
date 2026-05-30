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

# Explicit column lists for each stat type — prevents breakage if nflreadr adds columns.
# Must match actual DB table columns (minus created_at/updated_at which have defaults).
ngs_columns <- list(
  passing = c(
    "player_id", "player_display_name", "player_position", "season", "week",
    "attempts", "pass_yards", "pass_touchdowns", "interceptions",
    "passer_rating", "completions", "completion_percentage",
    "avg_time_to_throw", "avg_completed_air_yards", "avg_intended_air_yards",
    "avg_air_yards_differential", "aggressiveness", "max_completed_air_distance",
    "avg_air_yards_to_sticks", "completion_percentage_above_expectation",
    "expected_completion_percentage"
  ),
  rushing = c(
    "player_id", "player_display_name", "player_position", "season", "week",
    "carries", "rush_yards", "rush_touchdowns", "rush_first_downs", "rush_fumbles",
    "efficiency", "percent_attempts_gte_eight_defenders", "avg_time_to_los",
    "rush_yards_over_expected", "avg_rush_yards",
    "rush_yards_over_expected_per_att", "rush_pct_over_expected"
  ),
  receiving = c(
    "player_id", "player_display_name", "player_position", "season", "week",
    "targets", "receptions", "receiving_yards", "receiving_touchdowns",
    "receiving_fumbles", "receiving_air_yards", "receiving_yards_after_catch",
    "receiving_first_downs", "avg_cushion", "avg_separation",
    "avg_intended_air_yards", "percent_share_of_intended_air_yards",
    "catch_percentage", "avg_yac", "avg_expected_yac", "avg_yac_above_expectation"
  )
)

stat_types <- c("passing", "rushing", "receiving")

run_rows <- 0L # roadmap B0: rows written THIS run across all stat types (telemetry)

for (stat_type in stat_types) {
  table_name <- paste0("nextgen_", stat_type)
  expected_cols <- ngs_columns[[stat_type]]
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

    # Filter to weekly data and select only DB-matching columns
    available_cols <- intersect(expected_cols, colnames(ngs))
    missing_cols <- setdiff(expected_cols, colnames(ngs))
    if (length(missing_cols) > 0) {
      cat(sprintf("    NOTE: Missing columns from nflreadr: %s\n",
                   paste(missing_cols, collapse = ", ")))
    }

    ngs_weekly <- ngs |>
      filter(week > 0) |>
      select(all_of(available_cols)) |>
      as.data.frame()

    if (nrow(ngs_weekly) == 0) next

    # Upsert: delete season from this table then insert
    dbBegin(con)
    tryCatch({
      dbExecute(con, sprintf("DELETE FROM %s WHERE season = %d", table_name, yr))
      dbWriteTable(con, table_name, ngs_weekly, append = TRUE, row.names = FALSE)
      dbCommit(con)
      run_rows <- run_rows + nrow(ngs_weekly) # roadmap B0 (assignment lands in script scope)
      cat(sprintf("    Committed season %d: %d records\n", yr, nrow(ngs_weekly)))
    }, error = function(e) {
      dbRollback(con)
      cat(sprintf("    ERROR: Rolled back season %d: %s\n", yr, e$message))
    })
  }
}

cat("\nDone.\n")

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
  sibyl_emit_telemetry(run_rows, source = "tracking")
}
