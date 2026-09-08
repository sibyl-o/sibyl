#!/usr/bin/env Rscript
# Ingest MLB game results from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_games.R --season 2025
#   Rscript ingest_games.R --seasons 2023,2024,2025
#
# Environment variables:
#   DB_HOST     (default: localhost)
#   DB_PORT     (default: 5544)
#   DB_NAME     (default: devdb01)
#   DB_USER     (default: dro)
#   DB_PASSWORD (required, no default)

suppressPackageStartupMessages({
  library(baseballr)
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

cat("Ingesting MLB games for seasons:", paste(seasons, collapse = ", "), "\n")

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

run_rows <- 0L # roadmap B0: rows written THIS run (telemetry)
for (yr in seasons) {
  cat(sprintf("Loading %d games...\n", yr))

  sched_raw <- tryCatch(
    mlb_schedule(season = yr, level_ids = "1"),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load %d schedule: %s\n", yr, e$message))
      return(NULL)
    }
  )
  if (is.null(sched_raw) || nrow(sched_raw) == 0) next

  # Filter to regular season + postseason, deduplicate by game_pk
  # (postponed/rescheduled games appear on multiple dates — keep the latest)
  games_df <- sched_raw |>
    filter(
      series_description %in% c("Regular Season", "Wild Card Game",
                                 "Division Series", "League Championship Series",
                                 "World Series"),
      !is.na(game_pk)
    ) |>
    # Deliberately still ordering on the `game_date` INSTANT, not on
    # `official_date`. This picks which row survives when a postponed game appears
    # on several dates, and "the latest instant" is the one actually played —
    # `official_date` is day-resolution and would tie. Ordering is the one place
    # the UTC instant is the right field; the stored day is not.
    #
    # PARSED first, deliberately. `desc()` on the raw character column is a
    # BYTE-lexicographic sort, which equals chronological order only if every value
    # is the same fixed-width Zulu form — an invariant nothing enforces. A date-only
    # value, a millisecond form, or a `+00:00` offset each sort against `Z`
    # differently, so a placeholder row could outrank the played one. That mattered
    # less before: both rows produced the same stored day. It matters now, because
    # the surviving row's `official_date` is what gets written.
    arrange(game_pk, desc(as.POSIXct(game_date, tz = "UTC"))) |>
    distinct(game_pk, .keep_all = TRUE) |>
    transmute(
      game_id       = as.integer(game_pk),
      season        = as.integer(yr),
      # `official_date` is the game's LOCAL calendar date — what Kalshi tickers,
      # the MLB parser's ET date, and every downstream join mean by "the day this
      # game was played". `game_date` is the UTC INSTANT as a character string
      # ("2026-09-06T00:10:00Z"), so `as.Date(game_date)` truncated the STRING and
      # filed every game starting at or after 20:00 ET on the FOLLOWING day.
      #
      # Measured before the change: of the 15 games on 2026-09-05, three had a UTC
      # day different from their official date, and all three sat in `mlb_games`
      # under 2026-09-06. Season 2026 holds 2,430 rows.
      #
      # What that cost: `_make_mlb_settler` joins (game_date, home, away) on the
      # ticker's ET date, so a shifted row does not miss quietly — in a series it
      # matches the PREVIOUS NIGHT'S game between the same two teams and writes
      # that result into the append-only alpha_event_ledger. Verified against
      # statsapi: KXMLBGAME-26AUG052140DETSEA-DET is recorded as a DET win; DET won
      # on 2026-08-04 and SEA won on 2026-08-05.
      #
      # `domains/mlb/data/fetcher.py:167-186` already made exactly this correction
      # on 2026-07-24 (P0-3a) and says so in its own comment. This script runs
      # daily at 10:00 UTC and does DELETE-season-then-insert, so it was the last
      # writer every day and silently reverted that fix. A fix on one of two
      # writers is not a fix.
      game_date     = as.Date(official_date),
      home_team     = ifelse(as.character(teams_home_team_id) %in% names(team_map),
                             team_map[as.character(teams_home_team_id)], NA_character_),
      away_team     = ifelse(as.character(teams_away_team_id) %in% names(team_map),
                             team_map[as.character(teams_away_team_id)], NA_character_),
      home_score    = as.integer(teams_home_score),
      away_score    = as.integer(teams_away_score),
      venue         = as.character(venue_name),
      day_night     = ifelse(!is.na(day_night), substr(as.character(day_night), 1, 1), NA_character_),
      home_starter_id = NA_integer_,
      away_starter_id = NA_integer_,
      doubleheader  = as.character(ifelse(!is.na(double_header), double_header, "N")),
      game_number   = as.integer(ifelse(!is.na(game_number), game_number, 1L)),
      status        = as.character(ifelse(!is.na(status_detailed_state),
                                         status_detailed_state, "Scheduled")),
      series_game_number = as.integer(ifelse(!is.na(series_game_number),
                                             series_game_number, NA_integer_)),
      series_length = as.integer(ifelse(!is.na(games_in_series),
                                        games_in_series, NA_integer_))
    ) |>
    filter(!is.na(home_team), !is.na(away_team)) |>
    as.data.frame()

  # Back-fill starter IDs from MLB Stats API (probablePitcher hydration).
  # The mlb_pitching_stats table is season-level (no game_date), so we
  # query the API per-month to get actual starters for each game_pk.
  cat(sprintf("  Fetching starter IDs from MLB API for %d...\n", yr))
  game_pks <- games_df$game_id
  starter_map <- data.frame(
    game_id = integer(0),
    home_starter_id = integer(0),
    away_starter_id = integer(0)
  )

  month_ranges <- list(
    c("03-20", "03-31"), c("04-01", "04-30"), c("05-01", "05-31"),
    c("06-01", "06-30"), c("07-01", "07-31"), c("08-01", "08-31"),
    c("09-01", "09-30"), c("10-01", "10-31"), c("11-01", "11-15")
  )
  game_types <- c("R", "F", "D", "L", "W")

  for (mr in month_ranges) {
    start_date <- sprintf("%d-%s", yr, mr[1])
    end_date <- sprintf("%d-%s", yr, mr[2])
    for (gt in game_types) {
      api_url <- sprintf(
        "https://statsapi.mlb.com/api/v1/schedule?sportId=1&season=%d&gameType=%s&hydrate=probablePitcher&startDate=%s&endDate=%s",
        yr, gt, start_date, end_date
      )
      resp <- tryCatch(jsonlite::fromJSON(api_url, simplifyVector = FALSE), error = function(e) NULL)
      Sys.sleep(0.5)  # Rate limit MLB Stats API calls
      if (is.null(resp)) next
      for (d in resp$dates) {
        for (g in d$games) {
          gpk <- g$gamePk
          h_id <- g$teams$home$probablePitcher$id
          a_id <- g$teams$away$probablePitcher$id
          if (!is.null(h_id) || !is.null(a_id)) {
            starter_map <- rbind(starter_map, data.frame(
              game_id = as.integer(gpk),
              home_starter_id = ifelse(is.null(h_id), NA_integer_, as.integer(h_id)),
              away_starter_id = ifelse(is.null(a_id), NA_integer_, as.integer(a_id))
            ))
          }
        }
      }
    }
  }

  # Merge starter IDs into games_df
  if (nrow(starter_map) > 0) {
    games_df <- merge(
      games_df[, !names(games_df) %in% c("home_starter_id", "away_starter_id")],
      starter_map, by = "game_id", all.x = TRUE
    )
    # Ensure columns exist even if merge found nothing
    if (!"home_starter_id" %in% names(games_df))
      games_df$home_starter_id <- NA_integer_
    if (!"away_starter_id" %in% names(games_df))
      games_df$away_starter_id <- NA_integer_
    n_filled <- sum(!is.na(games_df$home_starter_id))
    cat(sprintf("  Starter IDs: %d/%d games matched (%.1f%%)\n",
                n_filled, nrow(games_df), n_filled / nrow(games_df) * 100))
  }

  # Final defensive dedup on game_id — the earlier `distinct(game_pk, ...)`
  # runs BEFORE the starter_map merge; if starter_map contains duplicate
  # game_ids (observed for historical seasons via the MLB API's
  # postseason / doubleheader continuation rows), the merge balloons rows
  # back up and the COPY hits an intra-batch PK violation. Backfill of
  # 2010-2021 surfaced this 2026-05-19; the production current-season
  # path never hit it because regular-season MLB API doesn't emit those
  # collisions.
  n_before_dedup <- nrow(games_df)
  games_df <- games_df[!duplicated(games_df$game_id), ]
  if (nrow(games_df) < n_before_dedup) {
    cat(sprintf("  Defensive dedup: %d → %d rows (dropped %d game_id duplicates)\n",
                n_before_dedup, nrow(games_df), n_before_dedup - nrow(games_df)))
  }

  # Refuse BEFORE the DELETE if any day failed to parse.
  #
  # `game_date` is NOT NULL, so an NA would abort the insert after the season has
  # already been deleted inside this transaction. Postgres rolls that back, so the
  # table survives — but it survives STALE, and it would go stale again every night
  # until a human noticed. This turns that into a loud stop before anything is
  # removed.
  #
  # Measured on the live 2026 frame before making the change: 2,465 rows after the
  # filter, of which 0 have `official_date` NA or empty and 0 fail `as.Date` —
  # including all 27 Postponed and 2 Completed Early rows. So this asserts a
  # property that currently holds rather than papering over one that does not.
  #
  # Deliberately NOT `coalesce(as.Date(official_date), as.Date(game_date))`: that
  # fallback silently reinstates the exact UTC-day defect being fixed, and does so
  # preferentially on postponed and rescheduled rows — the ones most likely to have
  # a hole, and the ones whose dates matter most. A loud stop beats a quiet wrong
  # day.
  n_bad <- sum(is.na(games_df$game_date))
  if (n_bad > 0) {
    stop(sprintf(
      paste0("ingest_games: %d of %d rows have an unparseable official_date for ",
             "season %d. Refusing to DELETE the season. Inspect the source rows; do ",
             "NOT fall back to the UTC game_date instant, which is the defect this ",
             "guard exists to prevent."),
      n_bad, nrow(games_df), yr))
  }

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_games WHERE season = %d", yr))
    dbWriteTable(con, "mlb_games", games_df, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(games_df) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s games inserted\n", yr, format(nrow(games_df), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_games")[[1]])
cat(sprintf("\nDone. Total games in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_games")
}
