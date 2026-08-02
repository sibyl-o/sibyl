#!/usr/bin/env Rscript
# Ingest NFL play-by-play data from nflfastR into PostgreSQL.
#
# Usage:
#   Rscript ingest_pbp.R --season 2024
#   Rscript ingest_pbp.R --seasons 2022,2023,2024
#
# Environment variables:
#   DB_HOST     (default: localhost)
#   DB_PORT     (default: 5433)
#   DB_NAME     (default: sibyl)
#   DB_USER     (default: dro)
#   DB_PASSWORD (required, no default)

suppressPackageStartupMessages({
  library(nflfastR)
  library(dplyr)
  library(DBI)
  library(RPostgres)
})

# Non-destructive season replace (2026-08-01 data-loss postmortem). Fail-closed:
# if the helper is missing we stop rather than fall back to a raw DELETE.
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

for (i in seq_along(args)) {
  if (args[i] == "--season" && i < length(args)) {
    seasons <- as.integer(args[i + 1])
  }
  if (args[i] == "--seasons" && i < length(args)) {
    seasons <- as.integer(strsplit(args[i + 1], ",")[[1]])
  }
}

if (is.null(seasons)) {
  # Default: current NFL season
  yr <- as.integer(format(Sys.Date(), "%Y"))
  mo <- as.integer(format(Sys.Date(), "%m"))
  seasons <- if (mo >= 9) yr else yr - 1
}

cat("Ingesting play-by-play for seasons:", paste(seasons, collapse = ", "), "\n")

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

# Helper: safely coerce to logical, keeping NAs
safe_logical <- function(x) {
  if (is.null(x)) return(NA)
  as.logical(x)
}

run_rows <- 0L # roadmap B0: rows written THIS run (telemetry)

for (yr in seasons) {
  cat(sprintf("Loading %d play-by-play...\n", yr))

  pbp_raw <- tryCatch(
    nflfastR::load_pbp(yr),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d: %s\n", yr, e$message))
      return(NULL)
    }
  )
  # An empty-but-NOT-NULL frame is the case the old `is.null()`-only guard let
  # through: nflfastR returns a well-formed 0-row frame when the upstream file
  # is published but empty, which then transmuted to 0 rows and committed a
  # DELETE-with-nothing-to-reinsert. Guard on the row count too.
  if (is.null(pbp_raw) || nrow(pbp_raw) == 0) {
    cat(sprintf("  WARNING: %d returned 0 play rows — skipping (stored plays left intact)\n", yr))
    next
  }

  # Transform to match actual DB schema exactly.
  # NOTE: plays table has NO season/week columns — those live in games table.
  # All boolean fields use R logical (→ PostgreSQL BOOLEAN).
  # Column names must match DB: qtr→quarter, quarter_seconds_remaining→time_seconds.
  pbp_clean <- pbp_raw |>
    transmute(
      game_id,
      play_id               = as.integer(play_id),

      # Teams
      posteam,
      defteam,

      # Situation
      quarter               = as.integer(qtr),
      time_seconds          = as.integer(quarter_seconds_remaining),
      down                  = as.integer(down),
      ydstogo               = as.integer(ydstogo),
      yardline_100          = as.integer(yardline_100),

      # Play outcome
      play_type,
      yards_gained          = as.integer(yards_gained),
      first_down            = as.logical(first_down),

      # Play categories
      pass                  = as.logical(pass),
      rush                  = as.logical(rush),
      special               = as.logical(special_teams_play),

      # Scoring
      touchdown             = as.logical(touchdown),
      pass_touchdown        = as.logical(pass_touchdown),
      rush_touchdown        = as.logical(rush_touchdown),
      return_touchdown      = as.logical(return_touchdown),
      extra_point_attempt   = as.logical(extra_point_attempt),
      two_point_attempt     = as.logical(two_point_attempt),
      field_goal_attempt    = as.logical(field_goal_attempt),
      kickoff_attempt       = as.logical(kickoff_attempt),
      punt_attempt          = as.logical(punt_attempt),

      # Turnovers
      fumble                = as.logical(fumble),
      interception          = as.logical(interception),
      fumble_lost           = as.logical(fumble_lost),

      # Other events
      timeout               = as.logical(timeout),
      penalty               = as.logical(penalty),
      penalty_yards         = as.integer(penalty_yards),
      qb_spike              = as.logical(qb_spike),
      qb_kneel              = as.logical(qb_kneel),

      # Advanced metrics
      epa                   = as.numeric(epa),
      wp                    = as.numeric(wp),
      wpa                   = as.numeric(wpa),
      vegas_wp              = as.numeric(vegas_wp),
      vegas_wpa             = as.numeric(vegas_wpa),
      success               = as.logical(success),

      # Passing metrics
      air_yards             = as.integer(air_yards),
      yards_after_catch     = as.integer(yards_after_catch),
      cpoe                  = as.numeric(cpoe),
      comp_air_epa          = as.numeric(comp_air_epa),
      comp_yac_epa          = as.numeric(comp_yac_epa),
      complete_pass         = as.logical(complete_pass),
      incomplete_pass       = as.logical(incomplete_pass),
      pass_length,
      pass_location,
      qb_hit                = as.logical(qb_hit),
      qb_scramble           = as.logical(qb_scramble),

      # Rushing metrics
      run_location,
      run_gap,

      # Players
      passer_player_id,
      passer_player_name,
      rusher_player_id,
      rusher_player_name,
      receiver_player_id,
      receiver_player_name,

      # Play style
      sack                  = as.logical(sack),
      shotgun               = as.logical(shotgun),
      no_huddle             = as.logical(no_huddle),
      qb_dropback           = as.logical(qb_dropback),

      # Score tracking
      posteam_score         = as.integer(posteam_score),
      defteam_score         = as.integer(defteam_score),
      score_differential    = as.integer(score_differential),
      posteam_score_post    = as.integer(posteam_score_post),
      defteam_score_post    = as.integer(defteam_score_post),
      score_differential_post = as.integer(score_differential_post),

      # Time tracking
      game_seconds_remaining = as.integer(game_seconds_remaining),
      half_seconds_remaining = as.integer(half_seconds_remaining),

      # Drive tracking
      drive                 = as.integer(drive),
      fixed_drive           = as.integer(fixed_drive),
      fixed_drive_result,

      # Conversion tracking
      third_down_converted  = as.logical(third_down_converted),
      fourth_down_converted = as.logical(fourth_down_converted),
      extra_point_result,
      field_goal_result,
      kick_distance         = as.integer(kick_distance),
      td_team,

      # First down types
      first_down_pass       = as.logical(first_down_pass),
      first_down_rush       = as.logical(first_down_rush),
      goal_to_go            = as.logical(goal_to_go),
      penalty_team,

      # Series tracking
      series                = as.integer(series),
      series_success        = as.logical(series_success),
      series_result,

      # Yardage breakdowns
      passing_yards         = as.numeric(passing_yards),
      receiving_yards       = as.numeric(receiving_yards),
      rushing_yards         = as.numeric(rushing_yards),
      pass_attempt          = as.logical(pass_attempt),
      rush_attempt          = as.logical(rush_attempt),
      return_yards          = as.numeric(return_yards),

      # Play events
      tackled_for_loss      = as.logical(tackled_for_loss),
      out_of_bounds         = as.logical(out_of_bounds),
      aborted_play          = as.logical(aborted_play),

      # Drive summary
      drive_play_count      = as.integer(drive_play_count),
      drive_time_of_possession = as.character(drive_time_of_possession),
      drive_first_downs     = as.integer(drive_first_downs),
      drive_inside20        = as.logical(drive_inside20),
      drive_ended_with_score = as.logical(drive_ended_with_score),
      drive_yards_penalized = as.integer(drive_yards_penalized),

      # Miscellaneous
      order_sequence        = as.numeric(order_sequence),
      temp                  = as.numeric(temp),
      wind                  = as.numeric(wind),
      weather               = as.character(weather),
      no_score_prob         = as.numeric(no_score_prob),
      def_wp                = as.numeric(def_wp),
      game_half             = as.character(game_half),

      # QB and expected metrics
      qb_epa                = as.numeric(qb_epa),
      xyac_epa              = as.numeric(xyac_epa),
      xyac_fd               = as.logical(xyac_fd),
      xyac_mean_yardage     = as.numeric(xyac_mean_yardage),
      xyac_median_yardage   = as.numeric(xyac_median_yardage),
      xyac_success          = as.logical(xyac_success),

      # Special play results
      two_point_conv_result,
      play_type_nfl
    ) |>
    as.data.frame()

  # Replace the season's plays (plays has no season column, so join with games).
  # Guarded delete-then-insert in one transaction — see _safe_replace.R for why
  # the raw DELETE that used to live here destroyed 2025 and 2026.
  .res <- sibyl_safe_replace_season(
    con        = con,
    table      = "plays",
    delete_sql = sprintf(
      "DELETE FROM plays WHERE game_id IN (SELECT game_id FROM games WHERE season = %d)", yr
    ),
    new_data   = pbp_clean,
    count_sql  = sprintf(
      "SELECT COUNT(*) FROM plays WHERE game_id IN (SELECT game_id FROM games WHERE season = %d)",
      yr
    ),
    label      = sprintf("plays season %d", yr)
  )
  # roadmap B0: telemetry counts only rows that actually committed, so a
  # refused/rolled-back season surfaces as the 0-row warning in `sibyl ingest`.
  run_rows <- run_rows + .res$rows
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM plays")[[1]])
cat(sprintf("\nDone. Total plays in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "pbp")
}
