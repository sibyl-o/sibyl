#!/usr/bin/env Rscript
# Ingest per-game boxscore data (pitching + batting lines) from the MLB
# Stats API into PostgreSQL.
#
# Populates two tables:
#   mlb_game_pitching — one row per pitcher per game
#   mlb_game_batting  — one row per batter per game
#
# Usage:
#   Rscript ingest_boxscores.R --seasons 2022,2023,2024,2025
#   Rscript ingest_boxscores.R --season 2025
#
# Environment variables:
#   DB_HOST     (default: localhost)
#   DB_PORT     (default: 5544)
#   DB_NAME     (default: devdb01)
#   DB_USER     (default: dro)
#   DB_PASSWORD (required, no default)

suppressPackageStartupMessages({
  library(dplyr)
  library(DBI)
  library(RPostgres)
  library(jsonlite)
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

cat("Ingesting MLB boxscores for seasons:", paste(seasons, collapse = ", "), "\n")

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

# --- Team ID to abbreviation mapping (MLB Stats API IDs) ---
team_map <- c(
  "108" = "LAA", "109" = "ARI", "110" = "BAL", "111" = "BOS",
  "112" = "CHC", "113" = "CIN", "114" = "CLE", "115" = "COL",
  "116" = "DET", "117" = "HOU", "118" = "KCR", "119" = "LAD",
  "120" = "WSN", "121" = "NYM", "133" = "OAK", "134" = "PIT",
  "135" = "SDP", "136" = "SEA", "137" = "SFG", "138" = "STL",
  "139" = "TBR", "140" = "TEX", "141" = "TOR", "142" = "MIN",
  "143" = "PHI", "144" = "ATL", "145" = "CWS", "146" = "MIA",
  "147" = "NYY", "158" = "MIL"
)

# --- Ensure target tables exist ---
dbExecute(con, "
  CREATE TABLE IF NOT EXISTS mlb_game_pitching (
    game_id        INTEGER NOT NULL,
    season         INTEGER NOT NULL,
    game_date      DATE,
    player_id      INTEGER NOT NULL,
    team           TEXT,
    is_starter     BOOLEAN NOT NULL DEFAULT FALSE,
    ip             NUMERIC,
    hits_allowed   INTEGER,
    runs_allowed   INTEGER,
    earned_runs    INTEGER,
    walks          INTEGER,
    strikeouts     INTEGER,
    hr_allowed     INTEGER,
    pitches_thrown  INTEGER
  )
")

dbExecute(con, "
  CREATE TABLE IF NOT EXISTS mlb_game_batting (
    game_id        INTEGER NOT NULL,
    season         INTEGER NOT NULL,
    game_date      DATE,
    player_id      INTEGER NOT NULL,
    team           TEXT,
    ab             INTEGER,
    hits           INTEGER,
    hr             INTEGER,
    rbi            INTEGER,
    bb             INTEGER,
    so             INTEGER,
    pa             INTEGER
  )
")

#' Parse innings pitched string (e.g. "6.2" = 6 2/3 IP) to numeric.
#' The MLB API returns IP as a string where the decimal is thirds of an inning.
parse_ip <- function(ip_str) {
  if (is.null(ip_str) || is.na(ip_str) || ip_str == "") return(NA_real_)
  parts <- as.numeric(strsplit(as.character(ip_str), "\\.")[[1]])
  if (length(parts) == 1) return(parts[1])
  # "6.2" means 6 and 2/3 innings
  parts[1] + parts[2] / 3.0
}

#' Safely extract a numeric value from a nested list, returning default if NULL/missing.
safe_int <- function(x, default = NA_integer_) {
  if (is.null(x) || length(x) == 0) return(default)
  v <- suppressWarnings(as.integer(x))
  if (is.na(v)) default else v
}

#' Parse player boxscore data for one side (home or away).
#'
#' @param players Named list from boxscore$teams$home$players (or away).
#' @param team_id Character team ID (e.g. "147").
#' @param game_id Integer game PK.
#' @param season Integer season year.
#' @param game_date Date of the game.
#' @return A list with $pitching (data.frame) and $batting (data.frame).
parse_side <- function(players, team_id, game_id, season, game_date) {
  team_abbr <- ifelse(
    as.character(team_id) %in% names(team_map),
    team_map[as.character(team_id)],
    NA_character_
  )

  pitch_rows <- list()
  bat_rows   <- list()

  # First pass: collect all pitchers with their sequenceNumber
  pitcher_entries <- list()
  for (pkey in names(players)) {
    p <- players[[pkey]]
    pid <- safe_int(p$person$id)
    if (is.na(pid)) next

    pstats <- p$stats
    if (!is.null(pstats$pitching) && length(pstats$pitching) > 0) {
      ps <- pstats$pitching
      ip_val <- parse_ip(ps$inningsPitched)
      has_pitching <- !is.na(ip_val) || safe_int(ps$strikeOuts, 0L) > 0 ||
                      safe_int(ps$pitchesThrown, 0L) > 0
      if (has_pitching) {
        # Use sequenceNumber from gameStatus to determine pitcher order
        # sequenceNumber == 1 is the starter (reliable, unlike named-list order)
        seq_num <- safe_int(p$gameStatus$sequenceNumber, NA_integer_)
        pitcher_entries[[length(pitcher_entries) + 1]] <- list(
          pid = pid, ps = ps, ip_val = ip_val, seq_num = seq_num
        )
      }
    }
  }

  # Sort pitchers by sequenceNumber (starter first), then build rows
  if (length(pitcher_entries) > 0) {
    seq_nums <- sapply(pitcher_entries, function(e) ifelse(is.na(e$seq_num), 999L, e$seq_num))
    pitcher_entries <- pitcher_entries[order(seq_nums)]
  }

  for (entry in pitcher_entries) {
    ps <- entry$ps
    # Starter is sequenceNumber == 1; if sequenceNumber unavailable,
    # fall back to first in sorted order
    is_starter <- (!is.na(entry$seq_num) && entry$seq_num == 1L) ||
                  (is.na(entry$seq_num) && length(pitch_rows) == 0L)
    pitch_rows[[length(pitch_rows) + 1]] <- data.frame(
      game_id        = as.integer(game_id),
      season         = as.integer(season),
      game_date      = as.Date(game_date),
      player_id      = as.integer(entry$pid),
      team           = team_abbr,
      is_starter     = is_starter,
      ip             = entry$ip_val,
      hits_allowed   = safe_int(ps$hits),
      runs_allowed   = safe_int(ps$runs),
      earned_runs    = safe_int(ps$earnedRuns),
      walks          = safe_int(ps$baseOnBalls),
      strikeouts     = safe_int(ps$strikeOuts),
      hr_allowed     = safe_int(ps$homeRuns),
      pitches_thrown  = safe_int(ps$pitchesThrown),
      stringsAsFactors = FALSE
    )
  }

  # Second pass: batting stats
  for (pkey in names(players)) {
    p <- players[[pkey]]
    pid <- safe_int(p$person$id)
    if (is.na(pid)) next

    pstats <- p$stats

    # --- Batting ---
    if (!is.null(pstats$batting) && length(pstats$batting) > 0) {
      bs <- pstats$batting
      ab_val  <- safe_int(bs$atBats)
      bb_val  <- safe_int(bs$baseOnBalls, 0L)
      hbp_val <- safe_int(bs$hitByPitch, 0L)
      sf_val  <- safe_int(bs$sacFlies, 0L)
      sh_val  <- safe_int(bs$sacBunts, 0L)
      # PA = AB + BB + HBP + SF + SH
      pa_val <- ifelse(
        is.na(ab_val), NA_integer_,
        as.integer(ab_val + bb_val + hbp_val + sf_val + sh_val)
      )
      # Only include players with at least 1 PA
      has_batting <- !is.na(pa_val) && pa_val > 0
      if (has_batting) {
        bat_rows[[length(bat_rows) + 1]] <- data.frame(
          game_id   = as.integer(game_id),
          season    = as.integer(season),
          game_date = as.Date(game_date),
          player_id = as.integer(pid),
          team      = team_abbr,
          ab        = ab_val,
          hits      = safe_int(bs$hits),
          hr        = safe_int(bs$homeRuns),
          rbi       = safe_int(bs$rbi),
          bb        = as.integer(bb_val),
          so        = safe_int(bs$strikeOuts),
          pa        = pa_val,
          stringsAsFactors = FALSE
        )
      }
    }
  }

  list(
    pitching = if (length(pitch_rows) > 0) do.call(rbind, pitch_rows) else NULL,
    batting  = if (length(bat_rows) > 0) do.call(rbind, bat_rows) else NULL
  )
}

# --- Main loop: per season ---
run_rows <- 0L # roadmap B0: rows written THIS run (telemetry)
for (yr in seasons) {
  cat(sprintf("Processing season %d boxscores...\n", yr))

  # Query mlb_games for finished games in this season
  game_rows <- dbGetQuery(con, sprintf(
    "SELECT game_id, game_date FROM mlb_games WHERE season = %d AND status = 'Final' ORDER BY game_date",
    yr
  ))

  if (nrow(game_rows) == 0) {
    cat(sprintf("  No Final games found for season %d — skipping\n", yr))
    next
  }
  cat(sprintf("  Found %d Final games to fetch\n", nrow(game_rows)))

  all_pitching <- list()
  all_batting  <- list()
  n_errors     <- 0L

  for (idx in seq_len(nrow(game_rows))) {
    gid   <- game_rows$game_id[idx]
    gdate <- game_rows$game_date[idx]

    # Log progress every 100 games
    if (idx %% 100 == 0 || idx == 1) {
      cat(sprintf("  [%d/%d] Fetching game %d (%s)...\n",
                  idx, nrow(game_rows), gid, as.character(gdate)))
    }

    api_url <- sprintf("https://statsapi.mlb.com/api/v1/game/%d/boxscore", gid)
    box <- tryCatch(
      fromJSON(api_url, simplifyVector = FALSE),
      error = function(e) {
        cat(sprintf("    WARNING: Failed to fetch game %d: %s\n", gid, e$message))
        return(NULL)
      }
    )
    if (is.null(box)) {
      n_errors <- n_errors + 1L
      Sys.sleep(0.33)
      next
    }

    # Parse home side
    home_team_id <- box$teams$home$team$id
    home_players <- box$teams$home$players
    if (!is.null(home_players) && length(home_players) > 0) {
      home <- parse_side(home_players, home_team_id, gid, yr, gdate)
      if (!is.null(home$pitching)) all_pitching[[length(all_pitching) + 1]] <- home$pitching
      if (!is.null(home$batting))  all_batting[[length(all_batting) + 1]]   <- home$batting
    }

    # Parse away side
    away_team_id <- box$teams$away$team$id
    away_players <- box$teams$away$players
    if (!is.null(away_players) && length(away_players) > 0) {
      away <- parse_side(away_players, away_team_id, gid, yr, gdate)
      if (!is.null(away$pitching)) all_pitching[[length(all_pitching) + 1]] <- away$pitching
      if (!is.null(away$batting))  all_batting[[length(all_batting) + 1]]   <- away$batting
    }

    # Rate limit: ~3 requests per second
    Sys.sleep(0.33)
  }

  # Combine into season data frames
  pitching_df <- if (length(all_pitching) > 0) do.call(rbind, all_pitching) else NULL
  batting_df  <- if (length(all_batting) > 0)  do.call(rbind, all_batting)  else NULL

  cat(sprintf("  Fetched %d games (%d errors)\n",
              nrow(game_rows) - n_errors, n_errors))
  if (!is.null(pitching_df)) {
    cat(sprintf("  Pitching rows: %s\n", format(nrow(pitching_df), big.mark = ",")))
  }
  if (!is.null(batting_df)) {
    cat(sprintf("  Batting rows:  %s\n", format(nrow(batting_df), big.mark = ",")))
  }

  # --- Delete-season-then-insert (idempotent) ---
  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_game_pitching WHERE season = %d", yr))
    dbExecute(con, sprintf("DELETE FROM mlb_game_batting WHERE season = %d", yr))

    if (!is.null(pitching_df) && nrow(pitching_df) > 0) {
      dbWriteTable(con, "mlb_game_pitching", pitching_df, append = TRUE, row.names = FALSE)
    }
    if (!is.null(batting_df) && nrow(batting_df) > 0) {
      dbWriteTable(con, "mlb_game_batting", batting_df, append = TRUE, row.names = FALSE)
    }

    dbCommit(con)
    run_rows <- run_rows +
      ifelse(is.null(pitching_df), 0L, nrow(pitching_df)) +
      ifelse(is.null(batting_df), 0L, nrow(batting_df)) # roadmap B0 (committed rows only; top-level loop → script scope; sums both tables)
    cat(sprintf("  Committed season %d: %s pitching + %s batting rows inserted\n",
                yr,
                format(ifelse(is.null(pitching_df), 0L, nrow(pitching_df)), big.mark = ","),
                format(ifelse(is.null(batting_df), 0L, nrow(batting_df)), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

# --- Summary ---
total_p <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_game_pitching")[[1]])
total_b <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_game_batting")[[1]])
cat(sprintf("\nDone. Totals in database: %s game pitching rows, %s game batting rows\n",
            format(total_p, big.mark = ","), format(total_b, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_boxscores")
}
