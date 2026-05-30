#!/usr/bin/env Rscript
# Ingest MLB rosters from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_rosters.R --season 2025
#   Rscript ingest_rosters.R --seasons 2023,2024,2025
#
# Uses baseballr::mlb_rosters() for each of the 30 MLB teams.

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

cat("Ingesting MLB rosters for seasons:", paste(seasons, collapse = ", "), "\n")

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

# All 30 MLB team IDs
team_ids <- c(108, 109, 110, 111, 112, 113, 114, 115, 116, 117,
              118, 119, 120, 121, 133, 134, 135, 136, 137, 138,
              139, 140, 141, 142, 143, 144, 145, 146, 147, 158)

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
  cat(sprintf("Loading %d rosters...\n", yr))

  all_rosters <- data.frame()

  for (tid in team_ids) {
    abbrev <- team_map[as.character(tid)]
    roster_raw <- tryCatch(
      mlb_rosters(team_id = tid, season = yr, roster_type = "40Man"),
      error = function(e) {
        cat(sprintf("  WARNING: Could not load %s (%d) roster: %s\n", abbrev, yr, e$message))
        return(NULL)
      }
    )
    Sys.sleep(0.5)  # Rate limit MLB Stats API calls
    if (is.null(roster_raw) || nrow(roster_raw) == 0) next

    roster_df <- roster_raw |>
      transmute(
        season    = as.integer(yr),
        team      = abbrev,
        player_id = as.integer(person_id),
        full_name = as.character(person_full_name),
        position  = as.character(ifelse(!is.na(position_abbreviation),
                                        position_abbreviation, NA_character_)),
        bats      = NA_character_,
        throws    = NA_character_,
        status    = as.character(ifelse(!is.na(status_description),
                                        status_description, "Active"))
      ) |>
      filter(!is.na(player_id)) |>
      as.data.frame()

    all_rosters <- rbind(all_rosters, roster_df)
  }

  if (nrow(all_rosters) == 0) next

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_rosters WHERE season = %d", yr))
    dbWriteTable(con, "mlb_rosters", all_rosters, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(all_rosters) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s roster entries inserted\n", yr, format(nrow(all_rosters), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_rosters")[[1]])
cat(sprintf("\nDone. Total roster entries in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_rosters")
}
