#!/usr/bin/env Rscript
# Ingest MLB season batting stats from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_batting.R --season 2025
#   Rscript ingest_batting.R --seasons 2023,2024,2025
#
# Uses FanGraphs batting leaders via baseballr::fg_batter_leaders().
# Maps FanGraphs columns to mlb_batting_stats schema.

suppressPackageStartupMessages({
  library(baseballr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# --- Chadwick crosswalk: FanGraphs → MLBAM IDs ---
# Ensures player_id uses the same MLBAM ID system as mlb_games
# and mlb_rosters (MLB Stats API IDs).
cat("Loading Chadwick player crosswalk...\n")
xwalk <- tryCatch(
  chadwick_player_lu() |>
    select(key_fangraphs, key_mlbam) |>
    filter(!is.na(key_fangraphs), !is.na(key_mlbam)) |>
    distinct(key_fangraphs, .keep_all = TRUE),
  error = function(e) {
    cat(sprintf("  WARNING: Chadwick crosswalk failed: %s\n", e$message))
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

cat("Ingesting MLB batting stats for seasons:", paste(seasons, collapse = ", "), "\n")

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
  cat(sprintf("Loading %d batting leaders...\n", yr))

  batting_raw <- tryCatch(
    fg_batter_leaders(startseason = yr, endseason = yr, qual = 1, ind = 1),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d batting: %s\n", yr, e$message))
      return(NULL)
    }
  )
  if (is.null(batting_raw) || nrow(batting_raw) == 0) next

  batting_df <- batting_raw |>
    transmute(
      season    = as.integer(yr),
      fg_id     = as.integer(playerid),
      team      = as.character(team_name_abb),
      games     = as.integer(G),
      pa        = as.integer(PA),
      ab        = as.integer(AB),
      hits      = as.integer(H),
      doubles   = as.integer(`2B`),
      triples   = as.integer(`3B`),
      hr        = as.integer(HR),
      rbi       = as.integer(RBI),
      bb        = as.integer(BB),
      so        = as.integer(SO),
      sb        = as.integer(SB),
      avg       = as.numeric(AVG),
      obp       = as.numeric(OBP),
      slg       = as.numeric(SLG),
      ops       = as.numeric(OPS)
    ) |>
    filter(!is.na(fg_id)) |>
    mutate(team = ifelse(nchar(team) > 3, substr(team, 1, 3), team)) |>
    left_join(xwalk, by = c("fg_id" = "key_fangraphs")) |>
    mutate(player_id = ifelse(!is.na(key_mlbam), as.integer(key_mlbam), fg_id)) |>
    select(-fg_id, -key_mlbam) |>
    as.data.frame()

  cat(sprintf("  %d batters loaded, %d with MLBAM IDs\n",
              nrow(batting_df), sum(!is.na(batting_df$player_id))))

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_batting_stats WHERE season = %d", yr))
    dbWriteTable(con, "mlb_batting_stats", batting_df, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(batting_df) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s batters inserted\n", yr, format(nrow(batting_df), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_batting_stats")[[1]])
cat(sprintf("\nDone. Total batting rows in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_batting")
}
