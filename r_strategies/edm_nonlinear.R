#!/usr/bin/env Rscript
# Strategy: empirical dynamic modeling (EDM) nonlinear simplex-projection
# forecast (rEDM).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "forecast" note: distinct MECHANISM from this theme's existing
# members -- `frac_diff_longmemory.R` (ARFIMA/GPH fractional-differencing,
# a LINEAR long-memory model) and `var_leadlag.R` (a LINEAR VAR). This sleeve
# instead does state-space reconstruction (Takens' theorem: a lagged
# embedding of the index-return series alone reconstructs the attractor of
# whatever nonlinear system generated it) and forecasts via SIMPLEX
# PROJECTION -- a weighted k-NN average over the embedding space, with no
# linear-model assumption at all. Not a rebuild of any amnestied sleeve
# (`forecast` did not lose a member to the wave-1 amnesty -- see the plan's
# Global Constraints; only trend/regime/xsec did).
#
# API-name resolution (T1/T13, resolved empirically against the INSTALLED
# rEDM 1.15.4 build per the plan's instruction -- "do not guess; inspect the
# installed package", `docs/runbooks/rstrat_wave2_p1_packages.md`'s T13
# section): `ls("package:rEDM")` on this machine returns `EmbedDimension` and
# `Simplex` (PascalCase) -- candidate 1 of the panel's two disputed naming
# conventions (`EmbedDimension`/`Simplex`, NOT `EmbedDim`/`simplex`). This
# sleeve calls `rEDM::EmbedDimension()` and `rEDM::Simplex()` exactly as
# exported; `args()` on both were inspected to confirm the parameter names
# used below (`dataFrame`, `lib`, `pred`, `E`/`maxE`, `Tp`, `columns`,
# `target`, `showPlot`).
#
# `lib`/`pred` semantics (verified empirically on this machine, not assumed
# from the docs alone -- see the T13 report for the full executed trace):
#   - Both take ROW-INDEX (1-based) range strings "start stop" into
#     `dataFrame`, NOT dates.
#   - `Simplex(..., lib = "A B", pred = "C D", Tp = 1)` returns one row per
#     TARGET time in [C, D+Tp] (i.e. D-C+2 rows, one more than the pred width
#     -- the leading row at time=C is a NaN-prediction padding artifact,
#     confirmed empirically). The row at target time T's `Predictions` column
#     is the one-step forecast of x[T] made from the ANCHOR at row T-Tp,
#     PROVIDED that anchor index is inside [C, D]. Genuine forecasting
#     BEYOND the last row actually present in `dataFrame` for Tp steps is
#     supported (`Observations` comes back NaN, `Predictions` is still
#     computed) -- verified directly, so this sleeve never needs to worry
#     about the very last decision date in a backtest lacking a "future" row
#     to predict.
#   - `identical()` re-run check confirms both `Simplex` and `EmbedDimension`
#     are fully deterministic given identical inputs (pure k-NN/least-squares
#     math, no RNG) -- including across different `numThreads` values for
#     `EmbedDimension` (verified `numThreads=1` vs the default 4 produce
#     `identical()` output) -- so `rstrat_seed()` is never called here.
#   - CRITICAL (verified, not merely asserted): expanding `lib` to include
#     rows that are chronologically AFTER a given `pred` anchor's own state
#     vector changes that anchor's forecast (the classic rEDM leak the plan
#     flags) -- confirmed by running the SAME pred request with a `lib` that
#     overlaps vs excludes the batch's own future rows and diffing the
#     `Predictions`/`Pred_Variance` columns (they differ). This sleeve's
#     `lib` is therefore ALWAYS fixed at "1 <the earliest anchor position in
#     the current forecast batch>" -- see the PIT assertions below, which are
#     the plan-mandated code-level check for this exact failure mode.
#
# Performance (plan-mandated microbench, BEFORE committing to the per-day-call
# design -- see the T13 report for the executed trace): one `EmbedDimension`
# call (maxE=8, 378-row lib / 126-row pred, the production E-search split
# size) took ~0.04s; one `Simplex` call (lib spanning 1500 rows, a 63-row
# BATCHED pred range, the production forecast-batch size) took ~0.003s.
# Batching (see design below) needs ~24 of EACH call across a ~1500-bar
# production history (1500/63 refit cycles) -- under 1.5s total, nowhere near
# the 1800s budget. A naive one-`Simplex`-call-per-DAY design (~1500 calls)
# would still likely fit, but the plan explicitly prefers batching when
# `pred` can cover a contiguous range in one call, so this sleeve does that.
#
# Signal (decision t: inputs <= t-1; earns r[t+1]):
#   Index RETURN series (`rstrat_market_index`, SIGNAL only -- see
#   `rstrat_scaled_ew_book`'s own header for why the index is never the
#   return source), embedded and forecast directly on RETURNS (per the plan's
#   literal "index-return window"), NOT log-price levels (unlike
#   `ssa_trend.R`/`emd_multiscale.R`, which reconstruct a log-price trend --
#   this sleeve's target column is the return series itself).
#
#   Two nested cadences, both keyed on DECISION date, walking forward in
#   REFIT_EVERY = 63-bar CYCLES (one cycle = one EmbedDimension call + one
#   BATCHED Simplex call covering every decision date in the cycle):
#     - E-SEARCH (re-search every 63 bars): at the cycle's first decision
#       date, avail = count of index-return bars with index date <= that
#       date's t-1 (PIT). PRODUCTION sizing: avail >= EDM_WINDOW_FULL (504)
#       -> window = 504 (the plan's literal "(t-504, t-1]"). SMALL-PANEL
#       FALLBACK (T5-T9 thin-data convention): avail < 504 -> window =
#       max(126, avail-1); below 126, skip the search entirely this cycle
#       (E stays at whatever was last frozen, or unset if none has ever
#       succeeded). Within that window, the LAST 25% (floor 20 bars) is held
#       out as an in-window validation slice; `EmbedDimension(dataFrame=...,
#       lib=<first 75%>, pred=<last known 25% anchors excluding the cutoff>,
#       maxE=8, Tp=1, columns="ret", target="ret")` evaluates E=1..8 in ONE
#       call. Excluding the cutoff as a prediction anchor keeps its Tp=1 target
#       no later than the known-return boundary. E_frozen <- the E with
#       the max finite rho (ties break to the lowest E via `which.max`'s
#       first-max convention). A search error, an empty/all-non-finite rho
#       result, or too-thin a window leaves E_frozen unchanged (carry the
#       last successfully searched E forward -- or "no forecast yet" if none
#       has ever succeeded).
#     - DAILY FORECAST (using the frozen E, one BATCHED call per cycle): for
#       EVERY decision date in the cycle (not just the first), the anchor
#       position is the last index-return row with index date <= that date's
#       OWN t-1 (so the forecast target genuinely differs day to day even
#       though the library/E are held fixed for the whole cycle -- the
#       "daily" forecast the plan calls for). `lib` is fixed at "1
#       <pos_boundary>" where pos_boundary is the CYCLE'S FIRST decision
#       date's own anchor -- i.e. strictly before every decision date's own
#       anchor in the cycle (PIT assertions below). `pred` spans every
#       distinct anchor position needed in the cycle in ONE contiguous range
#       (Simplex's own docs: "pred: ... A single contiguous range is
#       supported"). Reads each decision date's own forecast back out of the
#       Simplex result by matching the TARGET time column (anchor + Tp).
#       Exposure w[t] = 1 (long) if forecast > 0, else 0 (flat) -- a REAL
#       result either way, not a carry-forward. A non-finite forecast (no
#       valid anchor yet, E never frozen, a Simplex call error, or a NaN
#       Predictions value) carries the PREVIOUS day's exposure forward
#       (never a partial/hand-rolled fallback) -- the initial flat 0 if none
#       has yet succeeded.
#
# PIT assertions (plan-mandated, the classic rEDM look-ahead leak -- see the
# lib/pred semantics note above): for every cycle, `pos_boundary` (the lib's
# own last row) must be <= every anchor position used in that cycle's pred
# batch (`stopifnot(pos_boundary <= pos_min)`), which is equivalent to (and
# additionally asserted as) `lib` strictly excluding the earliest pred TARGET
# row (`target_min = pos_min + 1`, `stopifnot(pos_boundary < target_min)`).
# Both checks fire on every cycle that has a valid pos_boundary, not merely
# once at the top of the script.
#
# Book + returns: rstrat_scaled_ew_book (T4) over THIS script's own
# rstrat_panel is the sole source -- never reconciled against
# rstrat_market_index directly (see above). weights_list/returns come from
# the SAME w[] vector in the SAME pass -- no reconstructed second path. w in
# {0, 1} throughout (per plan).
#
# Swap-protocol (plan-mandated header note): rEDM 1.15.4 was VERIFIED STILL
# ON CRAN at T1 (not archived, despite being the design spec's flagged
# archival-risk package -- see the runbook). This sleeve's `suppressMessages
# (library(rEDM))` is UNGUARDED (no requireNamespace/tryCatch swallow) --
# exactly like every other package-backed sleeve in this suite -- so if rEDM
# ever re-archives on a future CRAN snapshot bump and disappears from a
# host's R library, this script fails to even load and R exits non-zero,
# which CONTRACT.md rule 1 turns into a loud "missing R package" round-skip,
# never a silent degrade-to-stub. The pre-identified replacement candidate
# (per the plan and the runbook) is a base-R analog of simplex projection
# (a from-scratch k-NN-on-embedding-vectors implementation) -- NOT sourcing
# rEDM from GitHub, which would break the dated-snapshot pin discipline the
# whole point of this package-risk process exists to preserve.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))
suppressMessages(library(rEDM))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

EDM_WINDOW_FULL  <- 504L   # production E-search window, bars, ending t-1 -- (t-504, t-1]
EDM_WINDOW_FLOOR <- 126L   # small-panel fallback floor -- below this, skip the E-search this cycle
REFIT_EVERY      <- 63L    # E-search + lib-refresh cadence, bars, keyed on decision date
MAX_E            <- 8L     # embedding dimensions searched, E = 1..MAX_E
VAL_FRAC         <- 0.25   # fraction of the E-search window held out as the in-window validation (pred) slice
MIN_VAL_LEN      <- 20L    # floor on the validation slice length
MIN_LIB_SEARCH_LEN <- 20L  # floor on the E-search's own lib slice length (defensive; structurally
                            # unreachable given EDM_WINDOW_FLOOR=126 and VAL_FRAC=0.25 always leave
                            # >= 126*(1-0.25) = 94 lib-search rows, but guarded rather than assumed)

# MIN_PANEL_DATES: a basic sanity floor on the sleeve's OWN return panel (the
# rstrat_scaled_ew_book book/return source), NOT the E-search's own
# 504-bar/126-bar-floor window requirement -- that is handled entirely inside
# the per-cycle E-search's own small-panel fallback (below EDM_WINDOW_FLOOR
# the search is simply skipped and E_frozen carried, same convention as
# ssa_trend.R/emd_multiscale.R/msgarch_regime.R). This constant only guards
# against a truly degenerate panel -- a handful of dates, not even enough to
# start the walk-forward loop.
MIN_PANEL_DATES <- 30L

# Select E using only targets observable at `known_end`. With Tp=1, the final
# prediction anchor must be known_end-1; passing the complete as-of frame would
# otherwise let EmbedDimension score that anchor against row known_end+1.
select_embedding_dimension <- function(data_frame, w_start, lib_search_end,
                                       known_end, max_e) {
  stopifnot(
    length(known_end) == 1L,
    is.finite(known_end),
    known_end >= 1L,
    known_end <= nrow(data_frame),
    w_start <= lib_search_end,
    lib_search_end < known_end
  )
  pred_start <- lib_search_end + 1L
  pred_end <- known_end - 1L
  if (pred_start >= pred_end) return(NA_integer_)

  # Both library and prediction anchors have Tp=1, so their latest targets
  # must be no later than the decision's information cutoff.
  stopifnot(lib_search_end + 1L <= known_end)
  stopifnot(pred_end + 1L <= known_end)
  selection_df <- data_frame[seq_len(known_end), , drop = FALSE]

  ed <- tryCatch(
    rEDM::EmbedDimension(
      dataFrame = selection_df,
      lib = paste(w_start, lib_search_end),
      pred = paste(pred_start, pred_end),
      maxE = max_e, Tp = 1L, columns = "ret", target = "ret", showPlot = FALSE
    ),
    error = function(e) NULL
  )
  if (is.null(ed) || nrow(ed) == 0L || !any(is.finite(ed$rho))) {
    return(NA_integer_)
  }
  as.integer(ed$E[which.max(ed$rho)])
}

# The sleeve's OWN panel -- the sole book/return source (T4 book helper).
# Never reconciled against rstrat_market_index (see header).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel) || length(panel$dates) < MIN_PANEL_DATES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Index RETURN series (SIGNAL only -- never the return source;
# rstrat_scaled_ew_book's own header: its per-date coverage floor can select
# a different constituent set than this script's own panel, breaking
# Sigma w*r == return). This sleeve embeds/forecasts the RETURN series
# directly (per the plan's literal "index-return window"), not a log-price
# level. ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
idx_ret   <- idx$ret
idx_dates <- idx$date

# ONE canonical dataFrame from which every EmbedDimension/Simplex call this
# script takes its PIT-safe view -- row `i` <-> idx_dates[i]/idx_ret[i].
# The E-selection helper truncates this frame at its known boundary. `time` is
# a plain 1-based row index (not a Date), matching every other position-indexed
# convention in this codebase's sleeves (e.g. `idx_ret[(pos-window+1):pos]`); the "time"
# column is only ever used internally by rEDM to align its own output rows
# back to a row position, never surfaced to Sibyl's own date axis.
full_df <- data.frame(time = seq_along(idx_ret), ret = idx_ret)

# PIT anchor position for EVERY panel decision date's "t-1", vectorized
# (findInterval is the vectorized equivalent of the T5-T9 precedent's
# per-refit `max(which(idx_dates <= tm1))` lookup -- needed here for every
# DAY, not just every refit, since unlike the carry-stale sleeves this one's
# own forecast target moves daily). `tm1_all[i]` is `panel$dates[i-1]` (the
# decision date `i`'s own t-1), NA for i=1 (no t-1 before the first panel
# date). `findInterval` returns 0 (not NA) when the query point is before
# every idx date -- normalized to NA below (no valid anchor yet).
n_dates <- length(panel$dates)
tm1_all <- c(NA, panel$dates[-n_dates])
anchor_pos <- findInterval(as.numeric(tm1_all), as.numeric(idx_dates))
anchor_pos[anchor_pos < 1L] <- NA_integer_

# --- Exposure w[t], keyed by DECISION date (panel$dates as character), fed
# STRAIGHT into rstrat_scaled_ew_book below -- the same vector this loop
# builds, no second/reconstructed code path. Walk forward in REFIT_EVERY=63
# -bar CYCLES: one EmbedDimension call (E-search) + one BATCHED Simplex call
# (covering every decision date in the cycle) per cycle. ---
w <- stats::setNames(rep(NA_real_, n_dates), as.character(panel$dates))
last_exposure <- 0     # flat until the first successful forecast (never-a-partial-fallback convention)
E_frozen <- NA_integer_ # not yet searched

cycle_starts <- seq(2L, n_dates, by = REFIT_EVERY)
for (cs in cycle_starts) {
  ce <- min(cs + REFIT_EVERY - 1L, n_dates)
  pos_boundary <- anchor_pos[cs]  # the CYCLE's first decision date's own anchor

  # --- E-search (re-search every cycle; skip + carry E_frozen if insufficient data) ---
  if (!is.na(pos_boundary) && pos_boundary >= EDM_WINDOW_FLOOR) {
    window_eff <- if (pos_boundary >= EDM_WINDOW_FULL) {
      EDM_WINDOW_FULL
    } else {
      max(EDM_WINDOW_FLOOR, pos_boundary - 1L)   # small-panel fallback (T5-T9 thin-data convention)
    }
    w_start <- pos_boundary - window_eff + 1L
    val_len <- max(MIN_VAL_LEN, as.integer(round(VAL_FRAC * window_eff)))
    lib_search_end <- pos_boundary - val_len
    if (lib_search_end - w_start + 1L >= MIN_LIB_SEARCH_LEN) {
      selected_E <- select_embedding_dimension(
        data_frame = full_df,
        w_start = w_start,
        lib_search_end = lib_search_end,
        known_end = pos_boundary,
        max_e = MAX_E
      )
      if (!is.na(selected_E)) {
        E_frozen <- selected_E
      }
      # else: leave E_frozen unchanged -- carry the last successfully
      # searched E forward (or NA if none has ever succeeded)
    }
  }
  # else: insufficient data this cycle for a re-search -- E_frozen carried as-is

  # --- Daily forecast (frozen E, ONE batched Simplex call for the cycle) ---
  fc_by_time <- NULL
  if (!is.na(pos_boundary) && !is.na(E_frozen)) {
    anchors_cycle <- anchor_pos[cs:ce]
    valid <- !is.na(anchors_cycle)
    if (any(valid)) {
      pos_min <- min(anchors_cycle[valid])
      pos_max <- max(anchors_cycle[valid])

      # PIT assertions (plan-mandated -- the classic rEDM leak): lib ends at
      # pos_boundary, which must be <= the EARLIEST anchor used in this
      # cycle's forecast batch (equivalently: lib strictly excludes every
      # pred TARGET row, target_min = pos_min + 1, since Tp = 1).
      target_min <- pos_min + 1L
      stopifnot(pos_boundary <= pos_min)
      stopifnot(pos_boundary < target_min)

      sx <- tryCatch(
        rEDM::Simplex(
          dataFrame = full_df,
          lib = paste(1L, pos_boundary),
          pred = paste(pos_min, pos_max),
          E = E_frozen, Tp = 1L, columns = "ret", target = "ret", showPlot = FALSE
        ),
        error = function(e) NULL
      )
      if (!is.null(sx)) {
        fc_by_time <- stats::setNames(sx$Predictions, as.character(sx$time))
      }
    }
  }

  for (di in cs:ce) {
    a <- anchor_pos[di]
    fval <- NA_real_
    if (!is.na(a) && !is.null(fc_by_time)) {
      key <- as.character(a + 1L)   # target time = anchor + Tp (Tp = 1)
      if (key %in% names(fc_by_time)) fval <- fc_by_time[[key]]
    }
    if (is.finite(fval)) {
      last_exposure <- if (fval > 0) 1 else 0
    }
    # else: non-finite forecast (no anchor yet / E never frozen / Simplex
    # error / NaN Predictions) -- carry the previous exposure forward
    w[[di]] <- last_exposure
  }
}

book <- rstrat_scaled_ew_book(panel, w)
rstrat_write_returns(opts$out, book$dates, book$returns)
if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, book$weights_list)
}
