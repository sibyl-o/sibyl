#!/usr/bin/env Rscript
# Ingest MLB standings from baseballr into PostgreSQL.
#
# Usage:
#   Rscript ingest_standings.R --season 2025
#   Rscript ingest_standings.R --seasons 2023,2024,2025
#
# Uses baseballr::mlb_standings() for end-of-season or current standings.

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

cat("Ingesting MLB standings for seasons:", paste(seasons, collapse = ", "), "\n")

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

# Team ID -> abbreviation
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

# Division code -> short form
div_map <- c(
  "American League East" = "ALE", "American League Central" = "ALC",
  "American League West" = "ALW", "National League East" = "NLE",
  "National League Central" = "NLC", "National League West" = "NLW"
)

# League extraction from division
league_map <- c(
  "ALE" = "AL", "ALC" = "AL", "ALW" = "AL",
  "NLE" = "NL", "NLC" = "NL", "NLW" = "NL"
)

divisions <- c("AL East", "AL Central", "AL West", "NL East", "NL Central", "NL West")

run_rows <- 0L # roadmap B0: rows written THIS run (telemetry)
for (yr in seasons) {
  cat(sprintf("Loading %d standings...\n", yr))

  # Use end-of-season date for completed seasons, today for current
  as_of <- if (yr < as.integer(format(Sys.Date(), "%Y"))) {
    sprintf("%d-10-01", yr)
  } else {
    format(Sys.Date(), "%Y-%m-%d")
  }

  all_standings <- data.frame()

  for (div in divisions) {
    div_raw <- tryCatch(
      bref_standings_on_date(date = as_of, division = div),
      error = function(e) {
        cat(sprintf("  WARNING: Could not load %d %s: %s\n", yr, div, e$message))
        return(NULL)
      }
    )
    if (is.null(div_raw) || nrow(div_raw) == 0) next

    # Map division name to short code
    div_short <- div_map[paste0(
      ifelse(startsWith(div, "AL"), "American", "National"),
      " League ",
      sub("^[AN]L ", "", div)
    )]
    lg <- league_map[div_short]

    div_df <- div_raw |>
      transmute(
        season     = as.integer(yr),
        team       = as.character(Tm),
        as_of_date = as.Date(as_of),
        wins       = as.integer(W),
        losses     = as.integer(L),
        run_diff   = as.integer(RS - RA),
        division   = div_short,
        league     = lg,
        games_back = ifelse(GB == "--", 0.0, as.numeric(GB))
      ) |>
      as.data.frame()

    all_standings <- rbind(all_standings, div_df)
  }

  if (nrow(all_standings) == 0) next

  standings_df <- all_standings

  dbBegin(con)
  tryCatch({
    dbExecute(con, sprintf("DELETE FROM mlb_standings WHERE season = %d", yr))
    dbWriteTable(con, "mlb_standings", standings_df, append = TRUE, row.names = FALSE)
    dbCommit(con)
    run_rows <- run_rows + nrow(standings_df) # roadmap B0 (committed rows only; top-level loop → script scope)
    cat(sprintf("  Committed season %d: %s standings rows inserted\n", yr, format(nrow(standings_df), big.mark = ",")))
  }, error = function(e) {
    dbRollback(con)
    cat(sprintf("  ERROR: Rolled back season %d: %s\n", yr, e$message))
  })
}

total <- as.integer(dbGetQuery(con, "SELECT COUNT(*) FROM mlb_standings")[[1]])
cat(sprintf("\nDone. Total standings rows in database: %s\n", format(total, big.mark = ",")))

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
  sibyl_emit_telemetry(run_rows, source = "mlb_standings")
}
