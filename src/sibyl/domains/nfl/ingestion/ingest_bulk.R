#!/usr/bin/env Rscript
# Bulk ingest nflreadr tables into PostgreSQL.
#
# Populates 8 tables that are either empty or need refreshing:
#   rosters_weekly, snap_counts, pfr_passing, pfr_defense,
#   combine, depth_charts, ftn_charting, participation
#
# Usage:
#   Rscript ingest_bulk.R                              # All tables, default seasons
#   Rscript ingest_bulk.R --seasons 2022,2023,2024     # Specific seasons
#   Rscript ingest_bulk.R --tables rosters,snap_counts # Specific tables only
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
seasons_arg <- NULL
tables_arg <- NULL

for (i in seq_along(args)) {
  if (args[i] == "--seasons" && i < length(args)) {
    seasons_arg <- as.integer(strsplit(args[i + 1], ",")[[1]])
  }
  if (args[i] == "--tables" && i < length(args)) {
    tables_arg <- strsplit(args[i + 1], ",")[[1]]
  }
}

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

# Allowlist of valid table names (prevents table name injection)
ALLOWED_TABLES <- c("rosters_weekly", "snap_counts", "pfr_passing", "pfr_defense",
                     "combine", "depth_charts", "ftn_charting", "participation")

run_rows <- 0L # roadmap B0: rows written THIS run (telemetry). Functions below
# accumulate into it via `<<-` since their dbWriteTable calls run in their own scope.

# Helper: safe load + write with delete-season upsert pattern
safe_ingest <- function(table_name, load_fn, seasons, transform_fn = identity) {
  stopifnot(table_name %in% ALLOWED_TABLES)
  cat(sprintf("\n=== %s ===\n", table_name))
  for (yr in seasons) {
    cat(sprintf("  Loading %d...\n", yr))
    data <- tryCatch(
      load_fn(yr),
      error = function(e) {
        cat(sprintf("    WARNING: Could not load %d: %s\n", yr, e$message))
        return(NULL)
      }
    )
    if (is.null(data) || nrow(data) == 0) {
      cat(sprintf("    No data for %d, skipping.\n", yr))
      next
    }

    data <- tryCatch(
      transform_fn(data, yr),
      error = function(e) {
        cat(sprintf("    WARNING: Transform failed for %d: %s\n", yr, e$message))
        return(NULL)
      }
    )
    if (is.null(data) || nrow(data) == 0) {
      cat(sprintf("    No records after transform for %d.\n", yr))
      next
    }

    dbBegin(con)
    tryCatch({
      dbExecute(con, sprintf("DELETE FROM %s WHERE season = %d", table_name, yr))
      dbWriteTable(con, table_name, as.data.frame(data), append = TRUE, row.names = FALSE)
      dbCommit(con)
      run_rows <<- run_rows + nrow(data) # roadmap B0 (committed rows only)
      cat(sprintf("    Committed season %d: %d records\n", yr, nrow(data)))
    }, error = function(e) {
      dbRollback(con)
      cat(sprintf("    ERROR: Rolled back season %d: %s\n", yr, e$message))
    })
  }
}


# ============================================================
# 1. ROSTERS (rosters_weekly table)
# ============================================================

ingest_rosters <- function(seasons) {
  safe_ingest("rosters_weekly",
    load_fn = function(yr) nflreadr::load_rosters(seasons = yr),
    seasons = seasons,
    transform_fn = function(data, yr) {
      data |>
        filter(week > 0) |>
        transmute(
          season              = as.integer(season),
          week                = as.integer(week),
          team                = as.character(team),
          gsis_id             = as.character(gsis_id),
          position            = as.character(position),
          depth_chart_position = as.character(depth_chart_position),
          jersey_number       = as.integer(jersey_number),
          status              = as.character(status),
          full_name           = as.character(full_name),
          first_name          = as.character(first_name),
          last_name           = as.character(last_name),
          birth_date          = as.Date(birth_date),
          height              = as.character(height),
          weight              = as.integer(weight),
          college             = as.character(college),
          espn_id             = as.character(espn_id),
          sportradar_id       = as.character(sportradar_id),
          yahoo_id            = as.character(yahoo_id),
          rotowire_id         = as.character(rotowire_id),
          pff_id              = as.character(pff_id),
          pfr_id              = as.character(pfr_id),
          fantasy_data_id     = as.character(fantasy_data_id),
          sleeper_id          = as.character(sleeper_id),
          years_exp           = as.integer(years_exp),
          headshot_url        = as.character(headshot_url),
          ngs_position        = as.character(ngs_position),
          entry_year          = as.integer(entry_year),
          rookie_year         = as.integer(rookie_year),
          draft_club          = as.character(draft_club),
          draft_number        = as.integer(draft_number),
          game_type           = as.character(game_type)
        ) |>
        filter(!is.na(gsis_id)) |>
        distinct(season, week, game_type, team, gsis_id, .keep_all = TRUE)
    }
  )
}


# ============================================================
# 2. SNAP COUNTS (2012+)
# ============================================================

ingest_snap_counts <- function(seasons) {
  # Actual DB PK: (pfr_player_id, game_id)
  # Actual DB columns include game_type and opponent
  safe_ingest("snap_counts",
    load_fn = function(yr) nflreadr::load_snap_counts(seasons = yr),
    seasons = seasons[seasons >= 2012],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          pfr_player_id   = as.character(pfr_player_id),
          game_id         = as.character(game_id),
          season          = as.integer(season),
          week            = as.integer(week),
          game_type       = as.character(game_type),
          player          = as.character(player),
          position        = as.character(position),
          team            = as.character(team),
          opponent        = as.character(opponent),
          offense_snaps   = as.integer(offense_snaps),
          offense_pct     = as.numeric(offense_pct),
          defense_snaps   = as.integer(defense_snaps),
          defense_pct     = as.numeric(defense_pct),
          st_snaps        = as.integer(st_snaps),
          st_pct          = as.numeric(st_pct)
        ) |>
        filter(!is.na(pfr_player_id), !is.na(game_id)) |>
        distinct(pfr_player_id, game_id, .keep_all = TRUE)
    }
  )
}


# ============================================================
# 3. PFR ADVANCED PASSING (2018+)
# ============================================================

ingest_pfr_passing <- function(seasons) {
  # Actual DB schema matches nflreadr column names directly:
  # pfr_player_id, game_id, season, week, game_type, pfr_game_id, team, opponent,
  # pfr_player_name, passing_drops, passing_drop_pct, receiving_drop, receiving_drop_pct,
  # passing_bad_throws, passing_bad_throw_pct, times_sacked, times_blitzed,
  # times_hurried, times_hit, times_pressured, times_pressured_pct
  safe_ingest("pfr_passing",
    load_fn = function(yr) nflreadr::load_pfr_advstats(seasons = yr, stat_type = "pass"),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          pfr_player_id       = as.character(pfr_player_id),
          game_id             = as.character(game_id),
          season              = as.integer(season),
          week                = as.integer(week),
          game_type           = as.character(game_type),
          pfr_game_id         = as.character(pfr_game_id),
          team                = as.character(team),
          opponent            = as.character(opponent),
          pfr_player_name     = as.character(pfr_player_name),
          passing_drops       = as.integer(passing_drops),
          passing_drop_pct    = as.numeric(passing_drop_pct),
          receiving_drop      = as.integer(receiving_drop),
          receiving_drop_pct  = as.numeric(receiving_drop_pct),
          passing_bad_throws  = as.integer(passing_bad_throws),
          passing_bad_throw_pct = as.numeric(passing_bad_throw_pct),
          times_sacked        = as.integer(times_sacked),
          times_blitzed       = as.integer(times_blitzed),
          times_hurried       = as.integer(times_hurried),
          times_hit           = as.integer(times_hit),
          times_pressured     = as.integer(times_pressured),
          times_pressured_pct = as.numeric(times_pressured_pct)
        ) |>
        filter(!is.na(pfr_player_id), week > 0)
    }
  )
}


# ============================================================
# 4. PFR ADVANCED DEFENSE (2018+)
# ============================================================

ingest_pfr_defense <- function(seasons) {
  # Actual DB schema matches nflreadr column names directly:
  # def_times_blitzed, def_times_hurried, def_times_hitqb, def_ints
  safe_ingest("pfr_defense",
    load_fn = function(yr) nflreadr::load_pfr_advstats(seasons = yr, stat_type = "def"),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          pfr_player_id              = as.character(pfr_player_id),
          game_id                    = as.character(game_id),
          season                     = as.integer(season),
          week                       = as.integer(week),
          game_type                  = as.character(game_type),
          pfr_player_name            = as.character(pfr_player_name),
          team                       = as.character(team),
          opponent                   = as.character(opponent),
          def_targets                = as.integer(def_targets),
          def_completions_allowed    = as.integer(def_completions_allowed),
          def_completion_pct         = as.numeric(def_completion_pct),
          def_yards_allowed          = as.integer(def_yards_allowed),
          def_yards_allowed_per_cmp  = as.numeric(def_yards_allowed_per_cmp),
          def_yards_allowed_per_tgt  = as.numeric(def_yards_allowed_per_tgt),
          def_receiving_td_allowed   = as.integer(def_receiving_td_allowed),
          def_passer_rating_allowed  = as.numeric(def_passer_rating_allowed),
          def_adot                   = as.numeric(def_adot),
          def_air_yards_completed    = as.integer(def_air_yards_completed),
          def_yards_after_catch      = as.integer(def_yards_after_catch),
          def_times_blitzed          = as.integer(def_times_blitzed),
          def_times_hurried          = as.integer(def_times_hurried),
          def_times_hitqb            = as.integer(def_times_hitqb),
          def_sacks                  = as.numeric(def_sacks),
          def_pressures              = as.integer(def_pressures),
          def_tackles_combined       = as.integer(def_tackles_combined),
          def_missed_tackles         = as.integer(def_missed_tackles),
          def_missed_tackle_pct      = as.numeric(def_missed_tackle_pct),
          def_ints                   = as.integer(def_ints)
        ) |>
        filter(!is.na(pfr_player_id), week > 0)
    }
  )
}


# ============================================================
# 5. NFL COMBINE (2000+)
# ============================================================

ingest_combine <- function(seasons) {
  # Combine data is loaded all at once (not per-season)
  cat("\n=== combine ===\n")
  cat("  Loading all combine data...\n")

  data <- tryCatch(
    nflreadr::load_combine(),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load combine: %s\n", e$message))
      return(NULL)
    }
  )
  if (is.null(data) || nrow(data) == 0) {
    cat("  No combine data available.\n")
    return()
  }

  # Actual DB: combine_id (serial, auto), season, draft_year, draft_team,
  # draft_round, draft_ovr, pfr_id, cfb_id, player_name, pos, school,
  # ht (text), wt (int), forty (numeric), bench (int), vertical (int),
  # broad_jump (int), cone (numeric), shuttle (numeric)
  data <- data |>
    transmute(
      season       = as.integer(season),
      draft_year   = as.integer(draft_year),
      draft_team   = as.character(draft_team),
      draft_round  = as.integer(draft_round),
      draft_ovr    = as.integer(draft_ovr),
      pfr_id       = as.character(pfr_id),
      cfb_id       = as.character(cfb_id),
      player_name  = as.character(player_name),
      pos          = as.character(pos),
      school       = as.character(school),
      ht           = as.character(ht),
      wt           = as.integer(wt),
      forty        = as.numeric(forty),
      bench        = as.integer(bench),
      vertical     = as.integer(vertical),
      broad_jump   = as.integer(broad_jump),
      cone         = as.numeric(cone),
      shuttle      = as.numeric(shuttle)
    ) |>
    filter(season %in% seasons) |>
    as.data.frame()

  if (nrow(data) == 0) {
    cat("  No combine data for requested seasons.\n")
    return()
  }

  # Deduplicate: keep first occurrence per (season, player_name) to avoid
  # unique constraint violation (e.g. two "Byron Young" in 2023 draft)
  data <- data |>
    distinct(season, player_name, .keep_all = TRUE) |>
    as.data.frame()

  dbBegin(con)
  tryCatch({
    for (yr in unique(data$season)) {
      dbExecute(con, sprintf("DELETE FROM combine WHERE season = %d", yr))
    }
    dbWriteTable(con, "combine", data, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <<- run_rows + nrow(data) # roadmap B0 (committed rows only)
    cat(sprintf("  Committed: %d combine records written\n", nrow(data)))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back combine: %s\n", e$message))
  })
}


# ============================================================
# 6. DEPTH CHARTS (2018+)
# ============================================================

ingest_depth_charts <- function(seasons) {
  # Actual DB: season, season_type, week, club_code, gsis_id, position,
  # depth_team (text), jersey_number, last_name, first_name, full_name,
  # formation, depth_position
  # nflreadr provides: season, club_code, week, game_type, depth_team,
  # last_name, first_name, football_name, formation, gsis_id, jersey_number,
  # position, elias_id, depth_position, full_name
  safe_ingest("depth_charts",
    load_fn = function(yr) nflreadr::load_depth_charts(seasons = yr),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          season         = as.integer(season),
          season_type    = as.character(game_type),
          week           = as.integer(week),
          club_code      = as.character(club_code),
          gsis_id        = as.character(gsis_id),
          position       = as.character(position),
          depth_team     = as.character(depth_team),
          jersey_number  = as.integer(jersey_number),
          last_name      = as.character(last_name),
          first_name     = as.character(first_name),
          full_name      = as.character(full_name),
          formation      = as.character(formation),
          depth_position = as.integer(depth_position)
        ) |>
        filter(!is.na(club_code), !is.na(gsis_id), !is.na(week)) |>
        distinct(gsis_id, club_code, season, season_type, week,
                 depth_team, formation, position, .keep_all = TRUE)
    }
  )
}


# ============================================================
# 7. FTN CHARTING (2022+)
# ============================================================

ingest_ftn_charting <- function(seasons) {
  # FTN charting loads all available data at once
  # Actual DB columns: nflverse_game_id, nflverse_play_id, ftn_game_id, season, week,
  # ftn_play_id, starting_hash, qb_location, n_offense_backfield, n_defense_box,
  # is_no_huddle, is_motion, is_play_action, is_screen_pass, is_rpo, is_trick_play,
  # is_qb_out_of_pocket, is_interception_worthy, is_throw_away, read_thrown,
  # is_catchable_ball, is_contested_ball, is_created_reception, is_drop,
  # is_qb_sneak, n_blitzers, n_pass_rushers, is_qb_fault_sack, date_pulled
  cat("\n=== ftn_charting ===\n")
  cat("  Loading FTN charting data...\n")

  data <- tryCatch(
    nflreadr::load_ftn_charting(seasons = seasons[seasons >= 2022]),
    error = function(e) {
      cat(sprintf("  WARNING: Could not load ftn_charting: %s\n", e$message))
      return(NULL)
    }
  )
  if (is.null(data) || nrow(data) == 0) {
    cat("  No FTN charting data available.\n")
    return()
  }

  data <- data |>
    transmute(
      nflverse_game_id        = as.character(nflverse_game_id),
      nflverse_play_id        = as.integer(nflverse_play_id),
      ftn_game_id             = as.character(ftn_game_id),
      season                  = as.integer(season),
      week                    = as.integer(week),
      ftn_play_id             = as.character(ftn_play_id),
      starting_hash           = as.character(starting_hash),
      qb_location             = as.character(qb_location),
      n_offense_backfield     = as.integer(n_offense_backfield),
      n_defense_box           = as.integer(n_defense_box),
      is_no_huddle            = as.logical(is_no_huddle),
      is_motion               = as.logical(is_motion),
      is_play_action          = as.logical(is_play_action),
      is_screen_pass          = as.logical(is_screen_pass),
      is_rpo                  = as.logical(is_rpo),
      is_trick_play           = as.logical(is_trick_play),
      is_qb_out_of_pocket     = as.logical(is_qb_out_of_pocket),
      is_interception_worthy  = as.logical(is_interception_worthy),
      is_throw_away           = as.logical(is_throw_away),
      read_thrown             = as.character(read_thrown),
      is_catchable_ball       = as.logical(is_catchable_ball),
      is_contested_ball       = as.logical(is_contested_ball),
      is_created_reception    = as.logical(is_created_reception),
      is_drop                 = as.logical(is_drop),
      is_qb_sneak             = as.logical(is_qb_sneak),
      n_blitzers              = as.integer(n_blitzers),
      n_pass_rushers          = as.integer(n_pass_rushers),
      is_qb_fault_sack        = as.logical(is_qb_fault_sack),
      date_pulled             = as.Date(date_pulled)
    ) |>
    as.data.frame()

  if (nrow(data) == 0) {
    cat("  No FTN charting records after transform.\n")
    return()
  }

  dbBegin(con)
  tryCatch({
    for (yr in unique(data$season)) {
      dbExecute(con, sprintf("DELETE FROM ftn_charting WHERE season = %d", yr))
    }
    dbWriteTable(con, "ftn_charting", data, append = TRUE, row.names = FALSE)
    dbCommit(con)
    cat(sprintf("  Committed: %d FTN charting records written\n", nrow(data)))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back ftn_charting: %s\n", e$message))
  })
}


# ============================================================
# 8. PARTICIPATION (2016+)
# ============================================================

ingest_participation <- function(seasons) {
  # participation table has no season column — use game_id-based delete
  # instead of safe_ingest which deletes by season.
  cat("\n=== participation ===\n")
  for (yr in seasons[seasons >= 2016]) {
    cat(sprintf("  Loading %d...\n", yr))
    data <- tryCatch(
      nflreadr::load_participation(seasons = yr),
      error = function(e) {
        cat(sprintf("    WARNING: Could not load %d: %s\n", yr, e$message))
        return(NULL)
      }
    )
    if (is.null(data) || nrow(data) == 0) {
      cat(sprintf("    No data for %d, skipping.\n", yr))
      next
    }

    data <- tryCatch(
      data |>
        transmute(
          nflverse_game_id       = as.character(nflverse_game_id),
          old_game_id            = as.character(old_game_id),
          play_id                = as.integer(play_id),
          possession_team        = as.character(possession_team),
          offense_formation      = as.character(offense_formation),
          offense_personnel      = as.character(offense_personnel),
          defenders_in_box       = as.integer(defenders_in_box),
          defense_personnel      = as.character(defense_personnel),
          number_of_pass_rushers  = as.integer(number_of_pass_rushers),
          players_on_play        = as.character(players_on_play),
          offense_players        = as.character(offense_players),
          defense_players        = as.character(defense_players),
          n_offense              = as.integer(n_offense),
          n_defense              = as.integer(n_defense),
          ngs_air_yards          = as.numeric(ngs_air_yards),
          time_to_throw          = as.numeric(time_to_throw),
          was_pressure           = as.logical(was_pressure),
          route                  = as.character(route),
          defense_man_zone_type  = as.character(defense_man_zone_type),
          defense_coverage_type  = as.character(defense_coverage_type),
          offense_names          = as.character(offense_names),
          defense_names          = as.character(defense_names),
          offense_positions      = as.character(offense_positions),
          defense_positions      = as.character(defense_positions),
          offense_numbers        = as.character(offense_numbers),
          defense_numbers        = as.character(defense_numbers)
        ),
      error = function(e) {
        cat(sprintf("    WARNING: Transform failed for %d: %s\n", yr, e$message))
        return(NULL)
      }
    )
    if (is.null(data) || nrow(data) == 0) {
      cat(sprintf("    No records after transform for %d.\n", yr))
      next
    }

    game_ids <- unique(data$nflverse_game_id)
    dbBegin(con)
    tryCatch({
      # Delete by game_id since participation has no season column
      dbExecute(con, sprintf(
        "DELETE FROM participation WHERE nflverse_game_id IN (%s)",
        paste(sprintf("'%s'", game_ids), collapse = ", ")
      ))
      dbWriteTable(con, "participation", as.data.frame(data), append = TRUE, row.names = FALSE)
      dbCommit(con)
      cat(sprintf("    Committed season %d: %d records (%d games)\n", yr, nrow(data), length(game_ids)))
    }, error = function(e) {
      dbRollback(con)
      cat(sprintf("    ERROR: Rolled back season %d: %s\n", yr, e$message))
    })
  }
}


# ============================================================
# MAIN: Run all or selected tables
# ============================================================

# Default seasons by table availability
default_seasons <- 2016:as.integer(format(Sys.Date(), "%Y"))

if (!is.null(seasons_arg)) {
  target_seasons <- seasons_arg
} else {
  target_seasons <- default_seasons
}

all_tables <- c("rosters", "snap_counts", "pfr_passing", "pfr_defense",
                "combine", "depth_charts", "ftn_charting", "participation")

if (!is.null(tables_arg)) {
  target_tables <- tables_arg
} else {
  target_tables <- all_tables
}

cat("==============================================\n")
cat("Sibyl Bulk Ingestion\n")
cat("==============================================\n")
cat("Seasons:", paste(target_seasons, collapse = ", "), "\n")
cat("Tables:", paste(target_tables, collapse = ", "), "\n")

if ("rosters" %in% target_tables)      ingest_rosters(target_seasons)
if ("snap_counts" %in% target_tables)  ingest_snap_counts(target_seasons)
if ("pfr_passing" %in% target_tables)  ingest_pfr_passing(target_seasons)
if ("pfr_defense" %in% target_tables)  ingest_pfr_defense(target_seasons)
if ("combine" %in% target_tables)      ingest_combine(target_seasons)
if ("depth_charts" %in% target_tables) ingest_depth_charts(target_seasons)
if ("ftn_charting" %in% target_tables) ingest_ftn_charting(target_seasons)
if ("participation" %in% target_tables) ingest_participation(target_seasons)

cat("\n==============================================\n")
cat("Bulk ingestion complete.\n")
cat("==============================================\n")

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
  sibyl_emit_telemetry(run_rows, source = "bulk")
}
