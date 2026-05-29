# Reusable ingest telemetry helper (roadmap B0).
#
# Closes the "NULL -> exit 0" silent-no-data gap: an R ingest that fetches
# nothing (e.g. an upstream API returns NULL) still exits 0, indistinguishable
# from real success. When SIBYL_TELEMETRY_FILE is set (by sibyl.cli.ingest_cli),
# the ingest writes a row-count sentinel there so the Python caller can WARN on
# a 0-row run instead of silently treating it as success.
#
# Base R only (no jsonlite) so it is dependency-free and safe to source from any
# ingest script. A no-op when SIBYL_TELEMETRY_FILE is unset (direct CLI runs).

sibyl_emit_telemetry <- function(rows, status = "ok", source = "") {
  f <- Sys.getenv("SIBYL_TELEMETRY_FILE")
  if (!nzchar(f)) {
    return(invisible(NULL))
  }
  rows <- tryCatch(as.integer(rows),
    warning = function(w) NA_integer_,
    error = function(e) NA_integer_
  )
  if (length(rows) != 1L || is.na(rows)) rows <- 0L
  # Escape any quotes/backslashes in the free-text fields for valid JSON.
  esc <- function(s) gsub('"', '\\\\"', gsub("\\\\", "\\\\\\\\", as.character(s)))
  line <- sprintf(
    '{"rows": %d, "status": "%s", "source": "%s"}',
    rows, esc(status), esc(source)
  )
  tryCatch(writeLines(line, f), error = function(e) invisible(NULL))
  # Echo to stderr for journal visibility (stdout is the script's own output).
  message(sprintf("[telemetry] %s: %d rows (%s)", source, rows, status))
  invisible(NULL)
}
