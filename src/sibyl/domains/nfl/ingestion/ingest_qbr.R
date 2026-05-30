#!/usr/bin/env Rscript
# Bulk ingest ESPN QBR data from nflreadr into espn_qbr table.
#
# Usage:
#   Rscript ingest_qbr.R                            # Current season
#   Rscript ingest_qbr.R --seasons 2006,2007,...,2024
#   Rscript ingest_qbr.R --season 2024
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

cat("Ingesting ESPN QBR for seasons:", paste(seasons, collapse = ", "), "\n")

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

# --- Load weekly QBR ---
cat("Loading QBR from nflreadr...\n")
qbr <- tryCatch(
  load_espn_qbr(seasons = seasons, summary_type = "week"),
  error = function(e) {
    cat(sprintf("ERROR loading QBR: %s\n", e$message))
    return(NULL)
  }
)

if (is.null(qbr) || nrow(qbr) == 0) {
  cat("No QBR data available. Exiting.\n")
  quit(status = 1)
}

cat(sprintf("Loaded %d QBR records across %d seasons\n", nrow(qbr), length(unique(qbr$season))))

# --- Map columns to espn_qbr schema ---
qbr_mapped <- qbr |>
  transmute(
    player_id   = as.character(player_id),
    season      = as.integer(season),
    game_week   = as.integer(game_week),
    season_type = tolower(season_type),
    name_display = name_display,
    team_abb    = team_abb,
    qbr_total   = as.numeric(qbr_total),
    qbr_raw     = as.numeric(qbr_raw),
    rank        = as.integer(rank),
    qualified   = as.logical(qualified),
    pts_added   = as.numeric(pts_added),
    epa_total   = as.numeric(epa_total),
    qb_plays    = as.integer(qb_plays),
    pass        = as.numeric(pass),
    run         = as.numeric(run),
    sack        = as.numeric(sack),
    penalty     = as.numeric(penalty),
    exp_sack    = as.numeric(exp_sack)
  ) |>
  as.data.frame()

# --- Upsert per season ---
total_inserted <- 0
for (yr in unique(qbr_mapped$season)) {
  season_data <- qbr_mapped[qbr_mapped$season == yr, ]
  cat(sprintf("  Season %d: %d records\n", yr, nrow(season_data)))

  dbBegin(con)
  tryCatch({
    # Delete existing records for this season
    dbExecute(con, sprintf("DELETE FROM espn_qbr WHERE season = %d", yr))

    if (nrow(season_data) > 0) {
      dbWriteTable(con, "espn_qbr", season_data, append = TRUE, row.names = FALSE)
      total_inserted <- total_inserted + nrow(season_data)
    }
    dbCommit(con)
    cat(sprintf("  Committed season %d\n", yr))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

cat(sprintf("Done. Inserted %d QBR records total.\n", total_inserted))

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
  sibyl_emit_telemetry(total_inserted, source = "qbr-history")
}
