#!/usr/bin/env Rscript
# Ingest MLB Statcast quality-of-contact metrics from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_statcast.R --season 2025
#   Rscript ingest_statcast.R --seasons 2023,2024,2025
#
# Uses baseballr::statcast_leaderboards() for exit velo, barrel%, xwOBA, etc.
# Aggregates to season-level per player (not pitch-level).

suppressPackageStartupMessages({
  library(baseballr)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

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

cat("Ingesting MLB Statcast data for seasons:", paste(seasons, collapse = ", "), "\n")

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
  cat(sprintf("Loading %d Statcast leaderboards...\n", yr))

  # Fetch exit velocity leaderboard (includes barrel%, hard-hit%, launch angle)
  ev_raw <- tryCatch(
    statcast_leaderboards(
      leaderboard = "exit_velocity_barrels",
      year = yr,
      player_type = "batter",
      min_pa = 25
    ),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d exit velo: %s\n", yr, e$message))
      return(NULL)
    }
  )

  # Fetch expected stats leaderboard (xBA, xSLG, xwOBA)
  xstats_raw <- tryCatch(
    statcast_leaderboards(
      leaderboard = "expected_statistics",
      year = yr,
      player_type = "batter",
      min_pa = 25
    ),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d expected stats: %s\n", yr, e$message))
      return(NULL)
    }
  )

  if (is.null(ev_raw) && is.null(xstats_raw)) next

  # Build base from exit velo data (as.data.frame to avoid data.table merge issues)
  if (!is.null(ev_raw) && nrow(ev_raw) > 0) {
    ev_df <- as.data.frame(ev_raw) |>
      transmute(
        player_id         = as.integer(player_id),
        exit_velocity_avg = as.numeric(avg_hit_speed),
        barrel_pct        = as.numeric(brl_percent),
        hard_hit_pct      = as.numeric(ev95percent),
        launch_angle_avg  = as.numeric(avg_hit_angle)
      ) |>
      filter(!is.na(player_id)) |>
      as.data.frame()
  } else {
    ev_df <- data.frame(
      player_id = integer(0),
      exit_velocity_avg = numeric(0),
      barrel_pct = numeric(0),
      hard_hit_pct = numeric(0),
      launch_angle_avg = numeric(0)
    )
  }

  # Build expected stats (as.data.frame to avoid data.table merge issues)
  if (!is.null(xstats_raw) && nrow(xstats_raw) > 0) {
    xs_df <- as.data.frame(xstats_raw) |>
      transmute(
        player_id = as.integer(player_id),
        xba       = as.numeric(est_ba),
        xslg      = as.numeric(est_slg),
        xwoba     = as.numeric(est_woba)
      ) |>
      filter(!is.na(player_id)) |>
      as.data.frame()
  } else {
    xs_df <- data.frame(
      player_id = integer(0),
      xba = numeric(0),
      xslg = numeric(0),
      xwoba = numeric(0)
    )
  }

  # Full outer join on player_id
  statcast_df <- merge(ev_df, xs_df, by = "player_id", all = TRUE) |>
    mutate(
      season       = as.integer(yr),
      sprint_speed = NA_real_,
      whiff_pct    = NA_real_,
      chase_pct    = NA_real_
    ) |>
    select(season, player_id, exit_velocity_avg, barrel_pct, hard_hit_pct,
           xba, xslg, xwoba, launch_angle_avg, sprint_speed, whiff_pct, chase_pct) |>
    as.data.frame()

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_statcast WHERE season = %d", yr))
    dbWriteTable(con, "mlb_statcast", statcast_df, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(statcast_df) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s Statcast rows inserted\n", yr, format(nrow(statcast_df), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_statcast")[[1]])
cat(sprintf("\nDone. Total Statcast rows in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_statcast")
}
