#!/usr/bin/env Rscript
# Strategy: Amihud illiquidity-premium cross-sectional tilt (base R, volume data).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "xsec" note -- a FOURTH distinct entrant in the reconstituted "xsec"
# theme, alongside `ica_residual_xsec.R` (T10, frozen fastICA-basis residual
# fade) and `dtw_pattern.R` (T11, per-name DTW pattern continuation), and a NEW
# hypothesis vs the retired `pca_residual_reversal.R`
# (`r_strategies/retired/pca_residual_reversal.R`, READ-ONLY reference,
# amnestied 2026-07-18; the xsec theme lost that member and every new xsec
# entrant this wave is a genuinely distinct hypothesis, not a rebuild -- say so
# per sleeve, per the plan's Global Constraints). Unlike all three prior xsec
# entrants (PCA eigenportfolio residual fade, ICA independent-component
# residual fade, per-name DTW pattern-match forecast), THIS sleeve is not a
# residual-cleaning or pattern-matching construction at all: it is a
# CHARACTERISTIC-BASED cross-sectional sort -- Amihud (2002) illiquidity, a
# direct per-name microstructure/liquidity proxy computed straight off
# close/volume, no residualization, no factor basis, no distance metric. The
# economic hypothesis is the textbook illiquidity premium: investors demand
# compensation for holding hard-to-trade names, so the cross-section of
# realized ILLIQUIDITY itself (not a price-based reversal/momentum signal)
# should cross-sectionally predict the next period's excess return -- long the
# illiquid tail, short the liquid tail.
#
# Amihud illiquidity measure (Amihud 2002; per name, per bar):
#   illiq_bar_j = |ret_j| / (close_j * volume_j)          (price impact per
#                                                            dollar traded)
# `close_j` and `volume_j` are that SAME bar's own values (the day the return
# `ret_j` was realized) -- both sourced from `rstrat_load_ohlcv` (PIT +
# bar-sanity: date <= --as-of, all-positive OHLC, high >= low), matched onto
# the sleeve's own `rstrat_panel(value = "ret")` return matrix's exact
# [date x ticker] grid (the union-aligned, halt-gap-guarded return matrix
# every reconciling sleeve uses for its realized-return leg -- see the
# `build_aligned_matrix` helper below, which is a pure date-match join, not a
# re-derivation of the gap guard: `mat`'s own NA-ness already encodes it).
# Guard (plan-mandated): volume > 0 and finite, AND close > 0 and finite (close
# is already guaranteed positive by `rstrat_load_ohlcv`'s own bar-sanity
# filter, checked again here defensively); any bar failing the guard, or whose
# own return is itself non-finite (a gap-guard-dropped or pre-listing date),
# contributes NA -- dropped from that name's rolling window, never a
# fabricated 0/Inf value.
#
# Rolling estimate (decision date == row position i in the sleeve's own
# aligned return matrix -- "i == t-1" in the plan's PIT terms, matching
# `dtw_pattern.R`'s own indexing convention: `mat[i, ]` is the LAST fully
# realized return, `mat[i+1, ]` is r[t+1]):
#   amihud_i(name) = mean(illiq_bar_j : j in window (i-62):i, j finite)
# a rolling AMIHUD_WINDOW = 63-bar mean of the per-bar illiquidity ratio,
# window ending t-1. In-window validity floor (plan-mandated, the T11 lesson
# applied here: EXCLUSION, never zero-feeding an uncomputable name): a name
# needs >= MIN_VALID_BARS = 42 finite illiq_bar values inside that 63-bar
# window to be included in this rebalance's cross-section at all; below that
# floor the name is DROPPED from this refit's signal vector entirely (never
# reaches `rstrat_neutralize_weights`, so it never carries a fabricated
# position derived from a thin sample) -- it may re-enter at the NEXT refit if
# its window then clears the floor.
#
# Signal = cross-sectional zscore(log(amihud)) at t-1, over exactly the
# surviving (>= MIN_VALID_BARS) names this refit. Log guard (plan-mandated):
# amihud > 0 -- a survivor whose 63-bar mean illiquidity is exactly zero or
# non-finite (a degenerate all-zero-return window) is additionally dropped
# before the log/z-score step, for the same "exclude, don't fabricate" reason.
# A refit where the surviving positive-amihud set has fewer than 2 names, or a
# zero-variance (degenerate) log-amihud cross-section, produces no book this
# period (`cur_weights <- NULL`, see below) -- z-scoring is not attempted on
# an unsupportable or degenerate sample.
#
# Book: `rstrat_neutralize_weights(z)` -- dollar-neutral, gross-normalized to
# 1 -- LONG the most-illiquid names (highest z, highest Amihud) and SHORT the
# most-liquid (lowest z), the illiquidity-premium tilt. Recomputed every
# REFIT_EVERY = 21 bars (a monthly rebalance -- Amihud is a slow-moving
# liquidity characteristic, not a fast signal, and a 63-bar rolling mean
# already smooths daily noise, so daily refits would only add turnover/cost
# for no informational gain). BETWEEN refits the exact SAME weight vector is
# CARRIED and re-emitted EVERY day (the T11 `dtw_pattern.R` daily-emission
# convention: "carried weights emitted DAILY" -- weights.jsonl gets one line
# per calendar day, not one line per 21-bar refit, so the reconciliation test
# can check Sigma w*r == return on every daily row). A refit producing no book
# (see above) writes an EMPTY book (`weights: {}`) for every day until the
# NEXT successful refit and realizes exactly 0 -- a valid flat period, not a
# skipped one (matches `rstrat_scaled_ew_book`'s own empty-book convention). A
# name missing its own next-day bar realizes 0 within that day's Sigma w*r sum
# (reference-sleeve "day-t missing-bar" convention, unchanged here).
#
# Cost caveat (plan-mandated, header note): the REAL cost of trading illiquid
# names is higher than the pre-registered flat cost_bps = 5.0 model applied
# uniformly across this sleeve's book in `roster.toml` -- by construction this
# sleeve's LONG leg is disproportionately the hardest-to-trade half of the
# universe (that is the entire point of an illiquidity tilt), so its true
# transaction-cost drag is understated by a flat-bps assumption that does not
# scale with the position's own illiquidity. `r_strategies/README.md`'s
# existing survivorship/cost-model caveats already flag that the flat cost
# model is a simplification for every sleeve in this suite; this sleeve is
# simply the one for which that simplification bites hardest, and is called
# out explicitly here rather than left implicit.
#
# CRWD data-error caveat (wave-2 P1 T2, `docs/runbooks/rstrat_wave2_p1_packages.md`
# + `r_strategies/README.md` Operative Thresholds): the 455-ticker price cache
# is split-adjusted (T2 gate cleared), with ONE known data-error exception --
# CRWD's pre-2023-06-29 prefix is ~4x mis-scaled (a source-ingest seam, not a
# real split; OPS ticket 2368 tracks the re-ingest). Until repaired, CRWD's own
# rolling Amihud estimate may be distorted for windows spanning that seam (a
# fake ~-75% single-day "return" inflates |ret| for any window containing it,
# transiently overstating CRWD's illiquidity and possibly pulling it into this
# sleeve's long leg on a fabricated basis) -- bounded to one name of 455 in a
# dollar-neutral book, not remediated in this sleeve's code (that is T2's
# cache-level fix to make, not a per-sleeve patch here).
#
# Determinism -- pure base-R arithmetic (rolling mean, log, z-score,
# `rstrat_neutralize_weights`), no random draw anywhere in this file. No
# `rstrat_seed()` call (no stochastic step).
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

AMIHUD_WINDOW  <- 63L   # rolling window ending t-1, bars, over the per-bar illiquidity ratio
MIN_VALID_BARS <- 42L   # in-window finite-bar floor; below this a name is EXCLUDED this rebalance
REFIT_EVERY    <- 21L   # monthly rebalance cadence, bars; carried + re-emitted daily between refits

# The sleeve's OWN panel -- reference-sleeve idiom (union-aligned return
# matrix, PIT + halt-gap guarded via rstrat_load_returns). This is the SOLE
# source of realized returns (Sigma w*r) and of the |ret| term feeding Amihud.
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat
n <- length(all_dates)
key <- as.character(all_dates)

FIRST_I <- AMIHUD_WINDOW   # earliest row position with a full 63-bar window (i-62):i
if (n <= FIRST_I) {
  # Not enough history to form even one window plus one realization -- no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Match each ticker's own (date, close) / (date, volume) -- sourced from
# rstrat_load_ohlcv (PIT + bar-sanity) -- onto `mat`'s exact [date x ticker]
# grid. Pure date-match join: `mat`'s own NA pattern (halt-gap-guarded returns)
# is never re-derived here, only intersected with the close/volume guard. ---
build_aligned_matrix <- function(target_mat, values_by_ticker) {
  out <- matrix(NA_real_, nrow(target_mat), ncol(target_mat), dimnames = dimnames(target_mat))
  rn <- rownames(target_mat)
  for (tk in colnames(target_mat)) {
    d <- values_by_ticker[[tk]]
    if (is.null(d)) next
    idx <- match(as.character(d$date), rn)
    ok <- !is.na(idx)
    if (any(ok)) out[idx[ok], tk] <- d$value[ok]
  }
  out
}

close_frames <- list()
vol_frames <- list()
for (tk in colnames(mat)) {
  ohlcv <- rstrat_load_ohlcv(opts$data_dir, tk, opts$as_of)
  if (is.null(ohlcv)) next
  close_frames[[tk]] <- data.frame(date = ohlcv$date, value = ohlcv$close)
  vol_frames[[tk]]   <- data.frame(date = ohlcv$date, value = ohlcv$volume)
}
close_mat <- build_aligned_matrix(mat, close_frames)
vol_mat   <- build_aligned_matrix(mat, vol_frames)

# Per-bar Amihud illiquidity ratio: |ret| / (close * volume). Guard: return,
# close, volume all finite; close > 0 (bar-sanity, re-checked defensively);
# volume > 0 (plan-mandated -- zero/negative volume is not a tradeable bar).
valid_bar <- is.finite(mat) & is.finite(close_mat) & close_mat > 0 &
  is.finite(vol_mat) & vol_mat > 0
illiq_mat <- matrix(NA_real_, n, ncol(mat), dimnames = dimnames(mat))
illiq_mat[valid_bar] <- abs(mat[valid_bar]) / (close_mat[valid_bar] * vol_mat[valid_bar])

# --- Refit every REFIT_EVERY bars; the resulting dollar-neutral book is
# CARRIED and re-emitted EVERY day between refits (T11 daily-emission
# convention). weights_list/port come from the exact same `cur_weights` object
# in the same pass -- no reconstructed second path. ---
cur_weights <- NULL   # carried book; NULL == "no book yet / last refit unsupportable"
port <- rep(NA_real_, n)
weights_list <- list()

for (i in FIRST_I:(n - 1L)) {
  refit_now <- ((i - FIRST_I) %% REFIT_EVERY) == 0L
  if (refit_now) {
    win <- illiq_mat[(i - AMIHUD_WINDOW + 1L):i, , drop = FALSE]
    n_valid <- colSums(is.finite(win))
    survivors <- names(n_valid)[n_valid >= MIN_VALID_BARS]

    cur_weights <- NULL
    if (length(survivors) >= 2L) {
      amihud_val <- vapply(survivors, function(nm) {
        col <- win[, nm]
        mean(col[is.finite(col)])
      }, numeric(1))
      pos_ok <- is.finite(amihud_val) & amihud_val > 0   # log guard: amihud > 0
      amihud_val <- amihud_val[pos_ok]
      if (length(amihud_val) >= 2L) {
        log_amihud <- log(amihud_val)
        sdv <- sd(log_amihud)
        if (is.finite(sdv) && sdv > 0) {
          z <- (log_amihud - mean(log_amihud)) / sdv
          cur_weights <- rstrat_neutralize_weights(z)   # long high-z (illiquid), short low-z (liquid)
        }
      }
    }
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
