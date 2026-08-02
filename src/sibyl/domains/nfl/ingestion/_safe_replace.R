# Non-destructive season replace for the NFL R ingestion scripts.
#
# WHY THIS EXISTS (2026-08-01 data-loss postmortem)
# -------------------------------------------------
# Production held, at rest:
#
#     season | games | plays
#     2026   | 272   | 0
#     2025   | 285   | 0
#     2024   | 285   | 49,492
#
# Two full seasons of play-by-play were gone. The proximate cause was ordering
# (`_ingest_all` ran the pbp script BEFORE the schedule script, and
# `DELETE FROM games` cascades to `plays` and `participation` — see schema.sql).
# That is fixed in `sibyl.cli.ingest_cli.NFL_ALL_INGEST_SCRIPTS`.
#
# But ordering alone leaves the ingest ONE bad fetch away from the same outcome,
# because the DELETE has already committed by the time you discover the new
# frame is empty. The repo's documented invariant is "delete-season-then-insert,
# so loads are idempotent". That invariant is worth keeping — it is what makes a
# re-run safe, and it removes rows upstream has retracted, which a bare UPSERT
# cannot do. What is NOT worth keeping is delete-then-insert being a data-loss
# channel.
#
# So the invariant stays and this helper closes the two ways it lost data:
#
#   1. EMPTY-FETCH GUARD. Every pre-fix guard tested `is.null(x)`. nflreadr /
#      nflfastR do not only return NULL on a bad day — they also return a
#      well-formed ZERO-ROW frame (upstream file published but empty, season not
#      yet released, a filtered join that matched nothing). A zero-row frame is
#      not NULL, so it sailed past the guard into
#      `DELETE FROM ...; dbWriteTable(<0 rows>)` and committed cleanly. This
#      helper refuses to delete anything when the incoming frame has no rows.
#
#   2. IMPLAUSIBLE-SHRINK GUARD. A partially-served upstream file (a few hundred
#      of ~50,000 plays) is not empty, so guard 1 does not catch it, and it is
#      not an error, so the transaction does not roll back. When the incoming
#      frame is less than `shrink_tolerance` of what is already stored, the
#      replace is refused. Operator override: `SIBYL_INGEST_ALLOW_SHRINK=1`
#      (announced loudly on stdout — it is deliberately not silent).
#
# The transaction is retained on top of both guards: it covers the third case,
# where the INSERT itself errors after the DELETE, and the whole replace must
# roll back rather than leave the season empty.
#
# Base R + DBI verbs only, resolved by bare name so a test harness can shim them.

sibyl_safe_replace_season <- function(con,
                                      table,
                                      delete_sql,
                                      new_data,
                                      label = NULL,
                                      count_sql = NULL,
                                      shrink_tolerance = 0.5) {
  if (is.null(label)) label <- table

  # --- guard 1: empty (NOT merely NULL) incoming frame ---------------------
  n_new <- if (is.null(new_data)) {
    0L
  } else {
    nr <- nrow(new_data)
    if (is.null(nr) || is.na(nr)) 0L else as.integer(nr)
  }

  if (n_new == 0L) {
    cat(sprintf(
      paste0(
        "  REFUSED: %s — fetched frame has 0 rows; refusing to DELETE stored rows.\n",
        "           (an empty upstream response is a fetch failure, not an empty season)\n"
      ),
      label
    ))
    return(list(status = "refused_empty", rows = 0L, deleted = FALSE, existing = NA_integer_))
  }

  # --- guard 2: implausible shrink vs what is already stored ---------------
  n_existing <- NA_integer_
  if (!is.null(count_sql)) {
    n_existing <- tryCatch(
      as.integer(dbGetQuery(con, count_sql)[[1]][1]),
      error = function(e) NA_integer_
    )
  }

  override <- nzchar(Sys.getenv("SIBYL_INGEST_ALLOW_SHRINK", ""))
  shrinking <- !is.na(n_existing) &&
    n_existing > 0L &&
    n_new < (as.numeric(n_existing) * shrink_tolerance)

  if (shrinking) {
    if (!override) {
      cat(sprintf(
        paste0(
          "  REFUSED: %s — incoming %d rows vs %d stored (< %.0f%%); refusing to DELETE.\n",
          "           Set SIBYL_INGEST_ALLOW_SHRINK=1 to force if the shrink is real.\n"
        ),
        label, n_new, n_existing, shrink_tolerance * 100
      ))
      return(list(
        status = "refused_shrink", rows = 0L, deleted = FALSE, existing = n_existing
      ))
    }
    cat(sprintf(
      "  OVERRIDE: %s — SIBYL_INGEST_ALLOW_SHRINK set; replacing %d stored rows with %d.\n",
      label, n_existing, n_new
    ))
  }

  # --- guarded delete-then-insert, in ONE transaction ----------------------
  # `ok <- TRUE` lands in this function's frame: tryCatch evaluates its `expr`
  # promise in the calling frame (unlike the handler, which is its own closure).
  ok <- FALSE
  dbBegin(con)
  tryCatch(
    {
      dbExecute(con, delete_sql)
      dbWriteTable(con, table, new_data, append = TRUE, row.names = FALSE)
      dbCommit(con)
      ok <- TRUE
    },
    error = function(e) {
      dbRollback(con)
      cat(sprintf("  ERROR: rolled back %s: %s\n", label, conditionMessage(e)))
    }
  )

  if (!ok) {
    return(list(status = "error", rows = 0L, deleted = FALSE, existing = n_existing))
  }

  cat(sprintf(
    "  Committed %s: %s rows written\n", label, format(n_new, big.mark = ",")
  ))
  list(status = "ok", rows = n_new, deleted = TRUE, existing = n_existing)
}

# Resolve a sibling file next to the *running* script. `commandArgs(FALSE)`
# carries `--file=<path>` under Rscript; falls back to the cwd for `source()`.
sibyl_script_dir <- function() {
  a <- commandArgs(trailingOnly = FALSE)
  fa <- sub("^--file=", "", a[grep("^--file=", a)][1])
  if (!is.na(fa) && nzchar(fa)) dirname(fa) else "."
}
