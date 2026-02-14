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
  port     = as.integer(Sys.getenv("DB_PORT", "5544")),
  dbname   = Sys.getenv("DB_NAME", "devdb01"),
  user     = Sys.getenv("DB_USER", "dro"),
  password = Sys.getenv("DB_PASSWORD", "sicillionbillions")
)
on.exit(dbDisconnect(con))

# Helper: safe load + write with delete-season upsert pattern
safe_ingest <- function(table_name, load_fn, seasons, transform_fn = identity) {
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

    dbExecute(con, sprintf("DELETE FROM %s WHERE season = %d", table_name, yr))
    dbWriteTable(con, table_name, as.data.frame(data), append = TRUE, row.names = FALSE)
    cat(sprintf("    -> %d records for %d\n", nrow(data), yr))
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
        distinct(season, week, team, gsis_id, .keep_all = TRUE)
    }
  )
}


# ============================================================
# 2. SNAP COUNTS (2012+)
# ============================================================

ingest_snap_counts <- function(seasons) {
  safe_ingest("snap_counts",
    load_fn = function(yr) nflreadr::load_snap_counts(seasons = yr),
    seasons = seasons[seasons >= 2012],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          season          = as.integer(season),
          week            = as.integer(week),
          game_id         = as.character(game_id),
          team            = as.character(team),
          player          = as.character(player),
          position        = as.character(position),
          pfr_player_id   = as.character(pfr_player_id),
          offense_snaps   = as.integer(offense_snaps),
          offense_pct     = as.numeric(offense_pct),
          defense_snaps   = as.integer(defense_snaps),
          defense_pct     = as.numeric(defense_pct),
          st_snaps        = as.integer(st_snaps),
          st_pct          = as.numeric(st_pct)
        ) |>
        filter(!is.na(pfr_player_id))
    }
  )
}


# ============================================================
# 3. PFR ADVANCED PASSING (2018+)
# ============================================================

ingest_pfr_passing <- function(seasons) {
  safe_ingest("pfr_passing",
    load_fn = function(yr) nflreadr::load_pfr_advstats(seasons = yr, stat_type = "pass"),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          season              = as.integer(season),
          week                = as.integer(week),
          team                = as.character(team),
          player              = as.character(pfr_player_name),
          pfr_player_id       = as.character(pfr_player_id),
          pass_attempts       = as.integer(pass_attempts),
          throwaways          = as.integer(throwaways),
          spikes              = as.integer(spikes),
          drops               = as.integer(drops),
          drop_pct            = as.numeric(drop_pct),
          bad_throws          = as.integer(bad_throws),
          bad_throw_pct       = as.numeric(bad_throw_pct),
          pocket_time         = as.numeric(pocket_time),
          times_blitzed       = as.integer(times_blitzed),
          times_hurried       = as.integer(times_hurried),
          times_hit           = as.integer(times_hit),
          times_pressured     = as.integer(times_pressured),
          times_pressured_pct = as.numeric(times_pressured_pct),
          batted_balls        = as.integer(batted_balls),
          on_tgt_throws       = as.integer(on_tgt_throws),
          on_tgt_pct          = as.numeric(on_tgt_pct),
          rpo_plays           = as.integer(rpo_plays),
          rpo_yards           = as.integer(rpo_yards),
          rpo_pass_att        = as.integer(rpo_pass_att),
          rpo_pass_yards      = as.integer(rpo_pass_yards),
          rpo_rush_att        = as.integer(rpo_rush_att),
          rpo_rush_yards      = as.integer(rpo_rush_yards),
          pa_pass_att         = as.integer(pa_pass_att),
          pa_pass_yards       = as.integer(pa_pass_yards)
        ) |>
        filter(!is.na(pfr_player_id), week > 0)
    }
  )
}


# ============================================================
# 4. PFR ADVANCED DEFENSE (2018+)
# ============================================================

ingest_pfr_defense <- function(seasons) {
  safe_ingest("pfr_defense",
    load_fn = function(yr) nflreadr::load_pfr_advstats(seasons = yr, stat_type = "def"),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          season                     = as.integer(season),
          week                       = as.integer(week),
          team                       = as.character(team),
          player                     = as.character(pfr_player_name),
          pfr_player_id              = as.character(pfr_player_id),
          def_targets                = as.integer(def_targets),
          def_completions_allowed    = as.integer(def_completions_allowed),
          def_completion_pct         = as.numeric(def_completion_pct),
          def_yards_allowed          = as.integer(def_yards_allowed),
          def_yards_allowed_per_cmp  = as.numeric(def_yards_allowed_per_cmp),
          def_yards_allowed_per_tgt  = as.numeric(def_yards_allowed_per_tgt),
          def_receiving_td_allowed   = as.integer(def_receiving_td_allowed),
          def_passer_rating_allowed  = as.numeric(def_passer_rating_allowed),
          def_adot                   = as.numeric(def_adot),
          def_air_yards_completed    = as.numeric(def_air_yards_completed),
          def_yards_after_catch      = as.numeric(def_yards_after_catch),
          def_blitzes                = as.integer(def_blitzes),
          def_hurries                = as.integer(def_hurries),
          def_qbkd                   = as.integer(def_qbkd),
          def_sacks                  = as.numeric(def_sacks),
          def_pressures              = as.integer(def_pressures),
          def_tackles_combined       = as.integer(def_tackles_combined),
          def_missed_tackles         = as.integer(def_missed_tackles),
          def_missed_tackle_pct      = as.numeric(def_missed_tackle_pct),
          def_interceptions          = as.integer(def_interceptions),
          def_pass_breakups          = as.integer(def_pass_breakups)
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

  data <- data |>
    transmute(
      season       = as.integer(season),
      pfr_id       = as.character(pfr_id),
      cfb_id       = as.character(cfb_id),
      player_name  = as.character(player_name),
      pos          = as.character(pos),
      school       = as.character(school),
      ht           = as.character(ht),
      wt           = as.numeric(wt),
      forty        = as.numeric(forty),
      bench        = as.numeric(bench),
      vertical     = as.numeric(vertical),
      broad_jump   = as.numeric(broad_jump),
      cone         = as.numeric(cone),
      shuttle      = as.numeric(shuttle),
      draft_ovr    = as.integer(draft_ovr),
      draft_round  = as.integer(draft_round),
      draft_pick   = as.integer(draft_pick),
      draft_team   = as.character(draft_team)
    ) |>
    filter(season %in% seasons) |>
    as.data.frame()

  if (nrow(data) == 0) {
    cat("  No combine data for requested seasons.\n")
    return()
  }

  for (yr in unique(data$season)) {
    dbExecute(con, sprintf("DELETE FROM combine WHERE season = %d", yr))
  }
  dbWriteTable(con, "combine", data, append = TRUE, row.names = FALSE)
  cat(sprintf("  -> %d combine records written\n", nrow(data)))
}


# ============================================================
# 6. DEPTH CHARTS (2018+)
# ============================================================

ingest_depth_charts <- function(seasons) {
  safe_ingest("depth_charts",
    load_fn = function(yr) nflreadr::load_depth_charts(seasons = yr),
    seasons = seasons[seasons >= 2018],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          season        = as.integer(season),
          week          = as.integer(week),
          club_code     = as.character(club_code),
          position      = as.character(position),
          depth_team    = as.integer(depth_team),
          full_name     = as.character(full_name),
          gsis_id       = as.character(gsis_id),
          jersey_number = as.integer(jersey_number),
          formation     = as.character(formation)
        ) |>
        filter(!is.na(club_code)) |>
        distinct(season, week, club_code, position, gsis_id, full_name, .keep_all = TRUE)
    }
  )
}


# ============================================================
# 7. FTN CHARTING (2022+)
# ============================================================

ingest_ftn_charting <- function(seasons) {
  # FTN charting loads all available data at once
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
      season                  = as.integer(season),
      week                    = as.integer(week),
      game_id                 = as.character(game_id),
      is_no_huddle            = as.logical(is_no_huddle),
      is_motion               = as.logical(is_motion),
      is_play_action          = as.logical(is_play_action),
      is_screen               = as.logical(is_screen),
      is_rpo                  = as.logical(is_rpo),
      is_trick_play           = as.logical(is_trick_play),
      n_pass_rushers           = as.integer(n_pass_rushers),
      is_qb_out_of_pocket     = as.logical(is_qb_out_of_pocket),
      is_interception_worthy  = as.logical(is_interception_worthy),
      is_throw_away           = as.logical(is_throw_away),
      is_catchable            = as.logical(is_catchable),
      is_contested_ball       = as.logical(is_contested_ball),
      is_created_reception    = as.logical(is_created_reception),
      is_drop                 = as.logical(is_drop),
      is_turnover_worthy      = as.logical(is_turnover_worthy),
      is_qb_sneak             = as.logical(is_qb_sneak)
    ) |>
    as.data.frame()

  if (nrow(data) == 0) {
    cat("  No FTN charting records after transform.\n")
    return()
  }

  for (yr in unique(data$season)) {
    dbExecute(con, sprintf("DELETE FROM ftn_charting WHERE season = %d", yr))
  }
  dbWriteTable(con, "ftn_charting", data, append = TRUE, row.names = FALSE)
  cat(sprintf("  -> %d FTN charting records written\n", nrow(data)))
}


# ============================================================
# 8. PARTICIPATION (2016+)
# ============================================================

ingest_participation <- function(seasons) {
  safe_ingest("participation",
    load_fn = function(yr) nflreadr::load_participation(seasons = yr),
    seasons = seasons[seasons >= 2016],
    transform_fn = function(data, yr) {
      data |>
        transmute(
          nflverse_game_id      = as.character(nflverse_game_id),
          play_id               = as.integer(play_id),
          possession_team       = as.character(possession_team),
          offense_formation     = as.character(offense_formation),
          offense_personnel     = as.character(offense_personnel),
          defenders_in_box      = as.integer(defenders_in_box),
          defense_personnel     = as.character(defense_personnel),
          number_of_pass_rushers = as.integer(number_of_pass_rushers),
          offense_players       = as.character(offense_players),
          defense_players       = as.character(defense_players),
          n_offense             = as.integer(n_offense),
          n_defense             = as.integer(n_defense)
        )
    }
  )
}


# ============================================================
# MAIN: Run all or selected tables
# ============================================================

# Default seasons by table availability
default_seasons <- 2016:2025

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
