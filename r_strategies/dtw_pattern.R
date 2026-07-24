#!/usr/bin/env Rscript
# Strategy: DTW nearest-neighbor pattern continuation (dtwclust).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "xsec" note -- a THIRD distinct entrant alongside `ica_residual_xsec.R`
# (T10) and the retired amnestied xsec member: this sleeve is PER-NAME
# pattern-matching (each name's own trailing shape vs its OWN history), not a
# cross-sectional factor/residual construction at all -- there is no shared
# basis (PCA/ICA) fit across names; every name's forecast is entirely
# self-contained. The cross-sectional element is only in the FINAL step
# (dollar-neutral demeaning of the per-name forecasts via
# `rstrat_neutralize_weights`), not in the signal-extraction mechanism itself.
#
# Microbench gate (panel-mandated, run BEFORE any of this sleeve's code was
# written -- "no ship-and-hope"): simulated one representative refit date's
# work on THIS machine -- 100 names x 97 historical 20-bar z-normalized
# windows each (stride 5, lookback 504), scored against a 20-bar query via
# BULK `proxy::dist(list(query), list_of_windows, method = "dtw_basic",
# window.size = 5)` per name (dtwclust registers `dtw_basic` with `proxy` on
# load -- verified via `proxy::pr_DB$get_entries()`, registered name
# `"DTW_BASIC"`, matched case-insensitively by `proxy::dist`'s own `method=`
# lookup). Result: 0.059-0.060 sec/refit-date (9700 DTW pairs), extrapolated
# to 50 rebalance dates (a 260-bar synthetic panel, refit every 5 bars) =~3.0
# sec, and to ~500 rebalance dates (the real ~1500-bar production cache,
# refit every 5 bars) =~30 sec -- both FAR under the 1200s gate. Ships at the
# full production sizing (n_keep=100, stride=5, lookback=504) with no
# shrink-and-rebench needed. See the T11 report for the executed trace.
#
# Look-ahead fix (panel-CRITICAL -- verbatim from the plan): a candidate
# historical window ending LATER than t-6 has an UNREALIZED next-5-bar
# forward return at decision time t (its own +5-bar target would still be in
# the future relative to what is known at t-1) -- using it would bake
# look-ahead into the training set. Concretely, with the query ending at
# position i (== t-1) and a candidate window ending at position e, the
# window's forward-return target spans (e+1):(e+5); PIT requires e+5 <= i,
# i.e. e <= i-5 == t-6. This sleeve enforces `e_max <- i - MIN_GAP_BARS`
# (`MIN_GAP_BARS = 5L`) as the LATEST legal candidate end -- never later.
#
# Signal (per name, at each refit date, decision position i == t-1 in the
# sleeve's own aligned union panel):
#   1. QUERY: z-normalize the name's own trailing QUERY_LEN=20-bar return
#      path ending at i (all QUERY_LEN bars must be finite; a degenerate
#      (zero-variance) or NA-containing query -> NA forecast, excluded from
#      that refit's cross-section, same convention `rstrat_neutralize_weights`
#      already applies to any non-finite entry).
#   2. CANDIDATES: that SAME name's own historical 20-bar return-path windows,
#      stride STRIDE=5, ending anywhere in (e_max - LOOKBACK, e_max] where
#      e_max = i - MIN_GAP_BARS (LOOKBACK=504 bars) -- clamped down to
#      QUERY_LEN at the near end so a window never starts before position 1.
#      This clamp IS the small-panel handling (below): when less than 504
#      bars of eligible history exist yet (e.g. this sleeve's own 260-bar
#      test fixture), the candidate set silently shrinks to whatever fits,
#      no special-casing needed. Each candidate additionally needs its own
#      FORECAST_HORIZON=5-bar forward return fully realized (both the window
#      and its forward target all-finite) to count as a valid neighbor.
#   3. FLOOR: fewer than MIN_NEIGHBORS=10 valid candidates this refit -> that
#      name's forecast is NA_real_ (T11 review -- corrects an earlier
#      forecast=0 convention that was misattributed to "the plan's own
#      wording"; no such plan text exists). A thin-pool name is EXCLUDED from
#      this refit's book (NA -> untraded): `rstrat_neutralize_weights` drops
#      any non-finite entry from both the demean and the gross-normalization
#      before force-zeroing its weight, so the name never carries an active
#      position it has no actual view to justify. This matches the T10/
#      reference-sleeve convention of excluding, not zero-feeding, an
#      uncomputable name. Same disposition as step 1's NA case (query itself
#      uncomputable) -- the two are merged at the caller (both mean "no
#      tradeable view this name, this refit"), distinguished only for
#      diagnostic clarity in this function's own return-value doc below.
#   4. NEIGHBORS: else, bulk DTW distance (`dtw_basic`, Sakoe-Chiba
#      `window.size = DTW_WINDOW = 5`) from the z-normalized query to every
#      valid z-normalized candidate window, k = min(K_NEIGHBORS=25, n_valid)
#      nearest by distance; forecast = mean of those neighbors' REALIZED
#      next-5-bar forward returns (already fully known at i, per the
#      look-ahead fix above).
#
# Book: cross-sectional `rstrat_neutralize_weights(forecast_raw)` (dollar-
# neutral, gross-normalized to 1) recomputed every REFIT_EVERY=5 bars.
# BETWEEN refits the exact SAME weight vector is CARRIED and re-emitted every
# single day (not just at refit dates) -- "daily lines in weights.jsonl" per
# the plan, so the weights/returns reconciliation is checkable day-by-day even
# though the signal itself only updates every 5th day. A refit that produces
# no book (fewer than 2 finite forecasts, or a degenerate/zero gross) writes
# an EMPTY book that day (and every day until the next successful refit) and
# realizes exactly 0 -- a valid flat period, not a skipped one (same
# empty-book-writes-`{}` convention as `rstrat_scaled_ew_book`). A name
# missing its own next-day bar realizes 0 within that day's Sigma w*r sum
# (reference-sleeve "day-t missing-bar" convention, unchanged here).
#
# Universe: `rstrat_cap_by_history(n_keep = N_KEEP = 100, t0 =
# rstrat_selection_date(series, SELECTION_WINDOW))`. SELECTION_WINDOW = 70L
# is the earliest bar-position at which >= MIN_NEIGHBORS=10 stride-5 candidate
# windows can structurally exist at all: floor((i - MIN_GAP_BARS -
# QUERY_LEN)/STRIDE) + 1 >= 10  =>  i >= 70 (this is a PIT selection-date
# choice -- ranking history length only through t0, never through --as-of,
# per `rstrat_selection_date`'s own survivorship-safety contract -- distinct
# from the PER-DATE small-panel LOOKBACK clamp in step 2 above).
#
# Determinism -- pure distance/mean math, no clustering step (a k-medoids
# init would add stochasticity for no edge, per the plan), no RNG draw
# anywhere in this file. No `rstrat_seed()` call (no stochastic step).
suppressMessages(library(dtwclust))
suppressMessages(library(proxy))
# proxy registration is dtwclust's .onLoad side effect -- fail LOUD at startup
# if absent (a mid-universe error in the 1800s tier would silently cost the
# Sunday scored-count). Verified empirically: proxy::pr_DB$get_entry_names()
# returns the registered name in UPPERCASE ("DTW_BASIC"), hence tolower().
stopifnot("dtw_basic" %in% tolower(proxy::pr_DB$get_entry_names()))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

QUERY_LEN       <- 20L    # trailing return-path length, both query and candidate windows
STRIDE          <- 5L     # candidate-window spacing within the lookback
LOOKBACK        <- 504L   # max historical span (bars) candidate windows are drawn from
FORECAST_HORIZON <- 5L    # bars used to realize each neighbor's continuation return
MIN_GAP_BARS    <- 5L     # candidate window end <= i - MIN_GAP_BARS (== t-6, look-ahead fix)
DTW_WINDOW      <- 5L     # dtw_basic Sakoe-Chiba window.size
K_NEIGHBORS     <- 25L    # target neighbor count
MIN_NEIGHBORS   <- 10L    # floor below which a name is excluded (NA) from this rebalance's book
REFIT_EVERY     <- 5L     # forecast recompute cadence, bars; carried + re-emitted daily between
N_KEEP          <- 100L   # universe cap
SELECTION_WINDOW <- 70L   # PIT ranking window for rstrat_selection_date (see header derivation)
MIN_HISTORY_FLOOR <- QUERY_LEN + MIN_GAP_BARS + FORECAST_HORIZON  # 30L: minimal viable per-name floor before ranking

# z-normalize a numeric vector; NULL on a degenerate (zero/non-finite sd) input
# -- the caller treats NULL exactly like an invalid/incomputable window.
znorm <- function(x) {
  s <- stats::sd(x)
  if (!is.finite(s) || s <= 0) return(NULL)
  (x - mean(x)) / s
}

# Per-name forecast at refit position i (== t-1) against the sleeve's own
# aligned union matrix `mat`. Returns NA_real_ (either the query itself is
# uncomputable, or fewer than MIN_NEIGHBORS valid historical candidates exist
# -- both mean "exclude this name from this refit's book", see the header),
# or the k-NN mean forward return.
dtw_forecast_one <- function(mat, i, name) {
  q_raw <- mat[(i - QUERY_LEN + 1L):i, name]
  if (any(!is.finite(q_raw))) return(NA_real_)
  qz <- znorm(q_raw)
  if (is.null(qz)) return(NA_real_)

  e_max <- i - MIN_GAP_BARS                              # latest legal window end (== t-6)
  e_min <- max(QUERY_LEN, e_max - LOOKBACK + 1L)          # small-panel clamp (shrinks to available history)
  if (e_max < e_min) return(NA_real_)
  e_seq <- seq(e_max, e_min, by = -STRIDE)

  win_list <- vector("list", length(e_seq))
  fwd <- rep(NA_real_, length(e_seq))
  keep <- logical(length(e_seq))
  for (k in seq_along(e_seq)) {
    e <- e_seq[k]
    w_raw <- mat[(e - QUERY_LEN + 1L):e, name]
    if (any(!is.finite(w_raw))) next
    f_raw <- mat[(e + 1L):(e + FORECAST_HORIZON), name]
    if (any(!is.finite(f_raw))) next
    wz <- znorm(w_raw)
    if (is.null(wz)) next
    win_list[[k]] <- wz
    fwd[k] <- prod(1 + f_raw) - 1
    keep[k] <- TRUE
  }
  n_valid <- sum(keep)
  # NA, never 0: a finite 0 would enter the demeaning and hand a no-view name
  # an active position (T11 review -- adversarial fixture showed -11% gross
  # on a thin name).
  if (n_valid < MIN_NEIGHBORS) return(NA_real_)

  valid_windows <- win_list[keep]
  valid_fwd <- fwd[keep]
  d <- as.numeric(proxy::dist(list(qz), valid_windows, method = "dtw_basic", window.size = DTW_WINDOW))
  k_use <- min(K_NEIGHBORS, n_valid)
  nn <- order(d)[seq_len(k_use)]
  mean(valid_fwd[nn])
}

# --- Universe: PIT-capped to the N_KEEP longest-history names, ranked ONLY
# through SELECTION_WINDOW's completion date (never through --as-of --
# survivorship-safety, see rstrat_cap_by_history's own contract). ---
series <- list()
for (tk in rstrat_universe(opts$data_dir)) {
  d <- rstrat_load_returns(opts$data_dir, tk, opts$as_of)
  if (is.null(d) || nrow(d) < MIN_HISTORY_FLOOR) next
  series[[tk]] <- d
}
t0 <- rstrat_selection_date(series, SELECTION_WINDOW)
if (is.null(t0)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
series <- rstrat_cap_by_history(series, N_KEEP, t0)
if (length(series) < 5) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

aligned <- rstrat_align(series, "union")
FIRST_I <- QUERY_LEN + MIN_GAP_BARS   # 25L: earliest i with e_max = i - MIN_GAP_BARS >= QUERY_LEN
if (is.null(aligned) || length(aligned$dates) <= FIRST_I) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
all_dates <- aligned$dates
mat <- aligned$mat
n <- length(all_dates)
key <- as.character(all_dates)

# --- Refit every REFIT_EVERY bars; the resulting dollar-neutral book is
# CARRIED and re-emitted EVERY day between refits (plan-mandated "daily
# lines"). weights_list/port come from the exact same `cur_weights` object in
# the same pass -- no reconstructed second path. ---
cur_weights <- NULL   # carried book; NULL == "no book yet / last refit degenerate"
port <- rep(NA_real_, n)
weights_list <- list()

for (i in FIRST_I:(n - 1L)) {
  refit_now <- ((i - FIRST_I) %% REFIT_EVERY) == 0L
  if (refit_now) {
    forecast_raw <- vapply(colnames(mat), function(nm) dtw_forecast_one(mat, i, nm), numeric(1))
    cur_weights <- rstrat_neutralize_weights(forecast_raw)   # NULL on <2 finite / degenerate gross
  }

  d_t <- key[i]
  if (is.null(cur_weights)) {
    weights_list[[d_t]] <- stats::setNames(numeric(0), character(0))
    port[i + 1L] <- 0
    next
  }
  weights_list[[d_t]] <- cur_weights
  nxt <- mat[i + 1L, names(cur_weights)]
  realized <- nxt
  realized[!is.finite(realized)] <- 0   # missing next-day bar: carry flat, realize 0
  port[i + 1L] <- sum(cur_weights * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])

if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, weights_list)
}
