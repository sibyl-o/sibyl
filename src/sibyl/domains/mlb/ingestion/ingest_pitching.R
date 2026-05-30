#!/usr/bin/env Rscript
# Ingest MLB season pitching stats from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_pitching.R --season 2025
#   Rscript ingest_pitching.R --seasons 2023,2024,2025
#
# Uses FanGraphs pitching leaders via baseballr::fg_pitcher_leaders().

suppressPackageStartupMessages({
  library(baseballr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# --- Chadwick crosswalk: FanGraphs → MLBAM IDs ---
# mlb_games stores MLBAM (Stats API) player IDs for starters;
# FanGraphs uses a separate ID system.  We convert here so
# pitching.py lookups match home_starter_id / away_starter_id.
cat("Loading Chadwick player crosswalk...\n")
xwalk <- tryCatch(
  chadwick_player_lu() |>
    select(key_fangraphs, key_mlbam) |>
    filter(!is.na(key_fangraphs), !is.na(key_mlbam)) |>
    distinct(key_fangraphs, .keep_all = TRUE),
  error = function(e) {
    cat(sprintf("  WARNING: Chadwick crosswalk failed: %s\n", e$message))
    cat("  Falling back to FanGraphs IDs (starter lookups will not match)\n")
    data.frame(key_fangraphs = integer(0), key_mlbam = integer(0))
  }
)
cat(sprintf("  Crosswalk loaded: %d entries\n", nrow(xwalk)))

# Load .env if DB_PASSWORD not already set
local({
  for (d in c(".", "..", "../..", "../../..", "../../../..", "../../../../..")) {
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
  if (args[i] == "--season" && i < length(args)) {
    seasons <- as.integer(args[i + 1])
  }
  if (args[i] == "--seasons" && i < length(args)) {
    seasons <- as.integer(strsplit(args[i + 1], ",")[[1]])
  }
}

if (is.null(seasons)) {
  seasons <- as.integer(format(Sys.Date(), "%Y"))
}

cat("Ingesting MLB pitching stats for seasons:", paste(seasons, collapse = ", "), "\n")

# --- Database connection ---
con <- dbConnect(
  RPostgres::Postgres(),
  host     = Sys.getenv("DB_HOST", "localhost"),
  port     = as.integer(Sys.getenv("DB_PORT", "5544")),
  dbname   = Sys.getenv("DB_NAME", "devdb01"),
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
  cat(sprintf("Loading %d pitching leaders...\n", yr))

  pitching_raw <- tryCatch(
    fg_pitcher_leaders(startseason = yr, endseason = yr, qual = 1, ind = 1),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d pitching: %s\n", yr, e$message))
      return(NULL)
    }
  )
  if (is.null(pitching_raw) || nrow(pitching_raw) == 0) next

  pitching_df <- pitching_raw |>
    transmute(
      season    = as.integer(yr),
      fg_id     = as.integer(playerid),
      team      = as.character(team_name_abb),
      games     = as.integer(G),
      gs        = as.integer(GS),
      ip        = as.numeric(IP),
      wins      = as.integer(W),
      losses    = as.integer(L),
      era       = as.numeric(ERA),
      whip      = as.numeric(WHIP),
      k9        = as.numeric(K_9),
      bb9       = as.numeric(BB_9),
      hr9       = as.numeric(HR_9),
      fip       = as.numeric(FIP)
    ) |>
    filter(!is.na(fg_id)) |>
    mutate(team = ifelse(nchar(team) > 3, substr(team, 1, 3), team)) |>
    left_join(xwalk, by = c("fg_id" = "key_fangraphs")) |>
    mutate(player_id = ifelse(!is.na(key_mlbam), as.integer(key_mlbam), fg_id)) |>
    select(-fg_id, -key_mlbam) |>
    as.data.frame()

  cat(sprintf("  %d pitchers loaded, %d with MLBAM IDs\n",
              nrow(pitching_df), sum(!is.na(pitching_df$player_id))))

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_pitching_stats WHERE season = %d", yr))
    dbWriteTable(con, "mlb_pitching_stats", pitching_df, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(pitching_df) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s pitchers inserted\n", yr, format(nrow(pitching_df), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_pitching_stats")[[1]])
cat(sprintf("\nDone. Total pitching rows in database: %s\n", format(total, big.mark = ",")))

# roadmap B0: emit per-run row count so the caller can detect a silent 0-row
# run (NULL fetch -> exit 0). No-op unless SIBYL_TELEMETRY_FILE is set.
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
  sibyl_emit_telemetry(run_rows, source = "mlb_pitching")
}
