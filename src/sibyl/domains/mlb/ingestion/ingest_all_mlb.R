#!/usr/bin/env Rscript
# Master orchestrator for MLB data ingestion.
#
# Calls all 7 ingestion scripts in dependency order:
#   1. Games (base table — other scripts reference game data)
#   2. Standings
#   3. Rosters
#   4. Batting stats
#   5. Pitching stats
#   6. Statcast
#   7. Boxscores (per-game pitching + batting for rolling features)
#
# Usage:
#   Rscript ingest_all_mlb.R --seasons 2023,2024,2025
#   Rscript ingest_all_mlb.R --season 2025

# --- Parse arguments (pass through to sub-scripts) ---
args <- commandArgs(trailingOnly = TRUE)
seasons_arg <- NULL

for (i in seq_along(args)) {
  if (args[i] %in% c("--season", "--seasons") && i < length(args)) {
    seasons_arg <- c(args[i], args[i + 1])
  }
}

if (is.null(seasons_arg)) {
  seasons_arg <- c("--season", format(Sys.Date(), "%Y"))
}

# Directory containing this script (all sub-scripts are co-located)
script_dir <- dirname(normalizePath(
  sub("--file=", "", commandArgs()[grep("--file=", commandArgs())]),
  mustWork = FALSE
))

if (is.na(script_dir) || script_dir == "" || script_dir == ".") {
  script_dir <- "."
}

scripts <- c(
  "ingest_games.R",
  "ingest_standings.R",
  "ingest_rosters.R",
  "ingest_batting.R",
  "ingest_pitching.R",
  "ingest_statcast.R",
  "ingest_boxscores.R"
)

cat("=== MLB Data Ingestion ===\n")
cat("Scripts directory:", script_dir, "\n")
cat("Arguments:", paste(seasons_arg, collapse = " "), "\n\n")

results <- list()
for (s in scripts) {
  script_path <- file.path(script_dir, s)
  cat(sprintf("--- Running %s ---\n", s))

  if (!file.exists(script_path)) {
    cat(sprintf("  SKIPPED: %s not found at %s\n\n", s, script_path))
    results[[s]] <- "SKIPPED"
    next
  }

  exit_code <- tryCatch(
    system2("Rscript", args = c(script_path, seasons_arg), stdout = "", stderr = ""),
    error = function(e) {
      cat(sprintf("  FAILED: %s\n", e$message))
      return(1L)
    }
  )

  if (exit_code == 0) {
    results[[s]] <- "OK"
  } else {
    results[[s]] <- sprintf("FAILED (exit %d)", exit_code)
  }
  cat("\n")
}

cat("=== Summary ===\n")
for (s in names(results)) {
  cat(sprintf("  %-25s %s\n", s, results[[s]]))
}
cat("\nDone.\n")
