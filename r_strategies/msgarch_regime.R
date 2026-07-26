#!/usr/bin/env Rscript
# Strategy: 2-regime Markov-switching GARCH regime timing (MSGARCH).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# NEW hypothesis vs the retired `threshold_ar_router.R` (amnestied trend/
# regime/xsec themes, see plan Global Constraints): the retired sleeve routed
# on an OBSERVABLE threshold of a fitted AR/TAR process (deterministic
# regime membership given the current observed level). This sleeve instead
# runs a LATENT-state Markov-switching GARCH: which of the two variance
# regimes is "active" at t-1 is never directly observed, only inferred as a
# filtered POSTERIOR PROBABILITY from the fitted model. Different mechanism
# (latent-state inference vs observable-threshold routing), same broad
# "regime" theme, a genuinely distinct entrant, not a rebuild of the retired
# one.
#
# API-dispute resolution (T8, resolved empirically against the INSTALLED
# MSGARCH 2.51 build per the plan's instruction -- "do not guess; inspect the
# installed package" -- see docs/runbooks/rstrat_wave2_p1_packages.md's T8
# section for the full trace, RESOLVED line appended there):
#   Candidate 1, `CreateSpec(switch.spec = list(K = 2))` alone (i.e. leaving
#     `variance.spec` at ITS OWN default, which is already the 2-element
#     `c("sGARCH", "sGARCH")`), was tried FIRST and throws:
#       "you can only use the variable K if you specified one regime in
#        variance.spec and distribution.spec"
#     -- `switch.spec$K` is documented (`?MSGARCH::CreateSpec`) as an
#     auto-EXPAND convenience for a caller who supplies a SINGLE-regime
#     variance.spec/distribution.spec; it is not a free-standing "give me K
#     regimes" switch, so this candidate as literally written does not work
#     against 2.51.
#   Candidate 2, `CreateSpec(variance.spec = list(model = c("sGARCH",
#     "sGARCH")))`, WORKS directly (this is in fact `CreateSpec()`'s own
#     documented default -- `args(MSGARCH::CreateSpec)` shows
#     `variance.spec = list(model = c("sGARCH", "sGARCH"))` verbatim) and
#     returns a `spec$K == 2` two-regime specification. THIS IS THE FORM
#     THIS SLEEVE USES (below, with an explicit `distribution.spec` added --
#     see next paragraph).
#   (A third form, `CreateSpec(variance.spec = list(model = "sGARCH"),
#     switch.spec = list(K = 2))` -- single-regime variance.spec + the K
#     auto-expand -- ALSO works and produces an identical two-regime sGARCH
#     spec; not used here since candidate 2's explicit two-element vector is
#     the more direct, self-documenting form and needs no reliance on the
#     auto-expand convenience path.)
#
# Distribution choice (design decision, not plan-mandated -- documented so a
# future reader doesn't have to re-derive it): `distribution.spec =
# list(distribution = c("std", "std"))` (Student-t innovations in both
# regimes), matching this wave's established fat-tailed-index-return
# convention (`tail_damped_vol_target.R`/T7 fits the same index series with
# `distribution.model = "std"` in rugarch). The `nu` (shape) parameter this
# distribution choice fits is NOT otherwise used by this sleeve's exposure
# formula (unlike T7, which damps directly on nu_hat) -- it is here purely
# because a Normal-innovation GARCH systematically understates fat-tailed
# index-return likelihoods, which can distort the fitted variance-persistence
# (alpha1/beta) estimates this sleeve DOES use for regime identification.
#
# Determinism (T7-carry-forward, load-bearing -- verified empirically on this
# machine, not assumed): `MSGARCH::FitML` optimizes via `optim(method =
# "BFGS")` from AUTOMATICALLY-CHOSEN starting parameters (per Ardia et al.
# (2019), `?MSGARCH::FitML`'s Details) -- there is no randomized-restart or
# stochastic-init step in the ML path (that is a `FitMCMC`-only concern, and
# this sleeve never calls `FitMCMC`, per the plan). Verified directly: fit the
# SAME window twice (`FitML(spec, win)` called twice, and again with
# `ctr = list(do.se = FALSE)` since this sleeve does not need the Hessian/SE
# block) and diff the coefficient vectors --
# `identical(fit1$par, fit2$par)` and `identical(fit1$loglik, fit2$loglik)`
# both TRUE, max abs diff 0, in all four combinations tried. No seed control
# exists or is needed (`args(MSGARCH::FitML)` exposes no rseed-style lever
# either, consistent with there being no RNG draw in the ML path to seed) --
# so this sleeve has NO STOCHASTIC STEP and does not call `rstrat_seed()`.
# This sleeve's OWN byte-identity check: run it twice on the SAME synthetic
# fixture (`--out`/`--weights-out` to two separate paths) and diff both files
# -- see the T8 report for the executed trace.
#
# Regime-identification method + label-instability (plan-mandated unit
# check, verified empirically on this machine -- see the T8 report for the
# full executed trace, summarized here):
#   MSGARCH does NOT guarantee regime "1" is the low-vol regime across
#   different fits (labels are an artifact of the optimizer's own internal
#   ordering, not economically meaningful on their own) -- this sleeve
#   IDENTIFIES the low-vol regime EACH refit from that SAME refit's fitted
#   parameters, never assumes a fixed label. For the sGARCH(1,1) variance
#   model, the (per-regime) closed-form UNCONDITIONAL variance is the
#   standard stationary-GARCH formula
#     sigma_k^2 = alpha0_k / (1 - alpha1_k - beta_k)
#   (see `msgarch_regime_sigma()` below) -- computed directly from
#   `fit$par`'s `alpha0_k`/`alpha1_k`/`beta_k` entries, NOT via
#   `MSGARCH::UncVol()`: that method simulates the full MIXED (regime-
#   averaged, transition-weighted) process and returns ONE overall number,
#   not a per-regime disaggregation, so it is the wrong tool for "which of
#   the two regimes is the low-vol one" (a per-regime, not per-process,
#   question). The regime with the SMALLER sigma_k is "low-vol" this refit;
#   its index (1 or 2) is looked up fresh every refit.
#   INVARIANCE CHECK (executed, not merely asserted -- see the T8 report):
#   fit a synthetic two-vol-regime series, then construct a hand-swapped
#   "regime 1 <-> regime 2" parameter vector (swapping alpha0/alpha1/beta/nu
#   AND the transition-probability parametrization consistently) and re-run
#   `MSGARCH::State()` directly against `spec` with the swapped `par` --
#   the RECOVERED low-vol-regime probability (via this same sigma-ranking
#   method, now picking the OTHER numeric index) was IDENTICAL to the
#   original (to float tolerance), confirming the identification is
#   invariant to which numeric label the optimizer happens to assign.
#
# Signal:
#   MSGARCH_WINDOW_FULL = 756 bars (~3y) of INDEX returns
#   (`rstrat_market_index`, SIGNAL only -- see `rstrat_scaled_ew_book`'s own
#   header for why the index is never the return source), window ending
#   t-1, refit every REFIT_EVERY = 42 bars, exposure carried STALE between
#   refits (no daily re-filtering -- pinning the between-refit semantics the
#   panel flagged as unspecified). Small-panel fallback (T5/T6/T7
#   convention): MSGARCH_WINDOW_FLOOR = 378 (half the full window) -- when
#   avail (index-history bars through t-1) is between the floor and the full
#   window, window_eff = max(378, avail - 1); below the floor, this refit is
#   INSUFFICIENT DATA -- skip it, carrying the previous refit's exposure
#   forward (or the initial flat 0 if no refit has yet succeeded), same
#   never-a-partial-fallback convention as every other refit-based sleeve in
#   this wave (T6/T7/T9).
#   `MSGARCH::FitML` (never `FitMCMC`, per the plan) on that window ->
#   `MSGARCH::State(fit)` (no `newdata`, so the filtered/smoothed
#   probabilities cover EXACTLY the fitted window -- its LAST row is the
#   filtered P(regime | data through t-1), and since the window ends at t-1
#   filtered == smoothed at that one endpoint, i.e. still PIT-safe) -> the
#   LAST ROW's probability for the regime identified as low-vol this refit
#   (see above) = P_lowvol.
#   momentum[t] = index cumulative return over (t-127, t-1] (127-bar
#   lookback, matching this codebase's established "(t-L, t-1]" -> L-bar
#   price-ratio convention, e.g. `range_vol_timing.R`/T5's own
#   `MOM_LOOKBACK <- 64L` for its "(t-64, t-1]" window) computed from
#   `idx$price` (the cumulative-return level), never re-derived from a
#   second path. MSGARCH_WINDOW_FLOOR (378) is comfortably above
#   MOM_LOOKBACK + 1 (128), so momentum is always computable once the GARCH
#   floor itself is met (the explicit guard below is defensive, not a live
#   branch on any panel this sleeve is expected to run against).
#   w[t] = P_lowvol * 1{momentum[t] > 0}, carried STALE between refits.
#   A fit error, non-finite/degenerate fitted parameters (including the
#   `do.plm = FALSE` default's -1e10 non-stationarity penalty -- see
#   `?MSGARCH::FitML`'s Details), a non-finite per-regime sigma, or a
#   `State()` failure are all treated as NON-CONVERGENCE for that refit:
#   carry the previous exposure forward (never a partial/hand-rolled
#   fallback). A successfully-fit refit with momentum <= 0 is a REAL result
#   of 0 (not a carry-forward) -- same convention as `range_vol_timing.R`.
#
# Book + returns: rstrat_scaled_ew_book (T4) over THIS script's own
# rstrat_panel is the sole source -- never reconciled against
# rstrat_market_index directly (see above). weights_list/returns come from
# the SAME w[] vector in the SAME pass -- no reconstructed second path.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))
suppressMessages(library(MSGARCH))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

MSGARCH_WINDOW_FULL  <- 756L   # production MS-GARCH fit window, bars, ending t-1
MSGARCH_WINDOW_FLOOR <- 378L   # small-panel fallback floor (half window) -- below, skip refit
REFIT_EVERY          <- 42L    # refit cadence, bars, keyed on decision date
MOM_LOOKBACK         <- 127L   # index momentum lookback, bars, over (t-127, t-1]

# MIN_PANEL_DATES: a basic sanity floor on the sleeve's OWN return panel (the
# rstrat_scaled_ew_book book/return source), NOT the MS-GARCH fit's own
# 756-bar/378-bar-floor window requirement -- that is handled entirely inside
# msgarch_exposure_signal()'s own small-panel fallback (below
# MSGARCH_WINDOW_FLOOR a refit is simply skipped and the previous exposure
# carried forward, same convention as ssa_trend.R/tail_damped_vol_target.R).
# This constant only guards against a truly degenerate panel -- a handful of
# dates, not even enough to start the refit loop.
MIN_PANEL_DATES <- 30L

# The sleeve's OWN panel -- the sole book/return source (T4 book helper).
# Never reconciled against rstrat_market_index (see header).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel) || length(panel$dates) < MIN_PANEL_DATES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Index return + price series (SIGNAL only -- never the return source;
# rstrat_scaled_ew_book's own header: its per-date coverage floor can select
# a different constituent set than this script's own panel, breaking
# Sigma w*r == return). ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
idx_ret   <- idx$ret
idx_price <- idx$price
idx_dates <- idx$date

# Resolved CreateSpec form (candidate 2 -- see header). Both regimes'
# variance model is sGARCH(1,1); Student-t innovations (design decision, see
# header).
spec <- CreateSpec(
  variance.spec = list(model = c("sGARCH", "sGARCH")),
  distribution.spec = list(distribution = c("std", "std"))
)

# Per-regime closed-form sGARCH(1,1) unconditional standard deviation (see
# header for why this, not MSGARCH::UncVol(), is the right tool). NA_real_ on
# a non-stationary/degenerate regime (alpha1_k + beta_k >= 1, or a
# non-positive/non-finite alpha0_k).
msgarch_regime_sigma <- function(par, k) {
  a0 <- par[[paste0("alpha0_", k)]]
  a1 <- par[[paste0("alpha1_", k)]]
  b  <- par[[paste0("beta_", k)]]
  denom <- 1 - a1 - b
  if (!is.finite(a0) || a0 <= 0 || !is.finite(denom) || denom <= 0) return(NA_real_)
  sqrt(a0 / denom)
}

# One refit's MS-GARCH low-vol-regime-probability x momentum exposure. `pos`
# is the last index-history position with idx_dates[pos] <= t-1 (PIT-safe:
# never reads past pos). Returns a finite exposure in [0, 1], or NA_real_
# (insufficient data / fit non-convergence / State() failure -- caller
# carries the previous refit's result forward on NA, i.e. "reuse previous
# refit's fit", never a partial/hand-rolled fallback). A successfully-fit
# refit with momentum <= 0 returns a definite 0 (a real result, not a
# carry-forward signal).
msgarch_exposure_signal <- function(idx_ret, idx_price, pos, spec) {
  avail <- pos
  if (avail < MSGARCH_WINDOW_FLOOR) return(NA_real_)
  if (avail < MOM_LOOKBACK + 1L) return(NA_real_)  # defensive; unreachable given FLOOR > MOM_LOOKBACK+1 (see header)
  window_eff <- if (avail >= MSGARCH_WINDOW_FULL) {
    MSGARCH_WINDOW_FULL
  } else {
    max(MSGARCH_WINDOW_FLOOR, avail - 1L)   # small-panel fallback (thin-data convention)
  }
  win <- idx_ret[(pos - window_eff + 1L):pos]

  fit <- tryCatch(
    MSGARCH::FitML(spec, win, ctr = list(do.se = FALSE)),  # do.se=FALSE: no Hessian/SE needed, verified byte-identical par vs do.se=TRUE (T8 determinism check)
    error = function(e) NULL
  )
  # NULL (fit error), any non-finite fitted parameter, or a loglik pinned at
  # the do.plm=FALSE non-stationarity penalty (-1e10, see ?MSGARCH::FitML's
  # Details) are all non-convergence for this refit -- carry previous.
  if (is.null(fit) || anyNA(fit$par) || any(!is.finite(fit$par)) ||
      !is.finite(fit$loglik) || fit$loglik <= -1e9) {
    return(NA_real_)
  }

  sigma1 <- msgarch_regime_sigma(fit$par, 1)
  sigma2 <- msgarch_regime_sigma(fit$par, 2)
  if (!is.finite(sigma1) || !is.finite(sigma2)) return(NA_real_)
  lowvol_k <- if (sigma1 <= sigma2) 1L else 2L  # re-identified fresh EVERY refit (labels not stable, see header)

  st <- tryCatch(MSGARCH::State(fit), error = function(e) NULL)
  if (is.null(st)) return(NA_real_)
  last_i <- dim(st$FiltProb)[1]
  p_lowvol <- suppressWarnings(as.numeric(st$FiltProb[last_i, 1, lowvol_k]))
  if (!is.finite(p_lowvol) || p_lowvol < 0 || p_lowvol > 1) return(NA_real_)

  mom <- idx_price[pos] / idx_price[pos - MOM_LOOKBACK] - 1
  if (!is.finite(mom)) return(NA_real_)

  if (mom > 0) p_lowvol else 0
}

# --- Exposure w[t], keyed by DECISION date (panel$dates as character), fed
# STRAIGHT into rstrat_scaled_ew_book below -- the same vector this loop
# builds, no second/reconstructed code path. Refit every REFIT_EVERY bars;
# between refits (and on a non-converging refit attempt) the exposure is
# carried STALE (unchanged) -- "reuse previous refit's fit". FIRST fit fails
# -> flat (0) until one converges. ---
n_dates <- length(panel$dates)
w <- stats::setNames(rep(NA_real_, n_dates), as.character(panel$dates))
last_exposure <- 0   # flat until the first successful refit (never-a-partial-fallback convention)
for (i in 2:n_dates) {
  refit_now <- ((i - 2L) %% REFIT_EVERY) == 0L
  if (refit_now) {
    tm1 <- panel$dates[i - 1L]
    matches <- which(idx_dates <= tm1)
    pos <- if (length(matches) == 0L) NA_integer_ else max(matches)
    sig <- if (!is.na(pos) && pos >= 1L) msgarch_exposure_signal(idx_ret, idx_price, pos, spec) else NA_real_
    if (is.finite(sig)) last_exposure <- sig
    # else: leave last_exposure unchanged -- reuse the previous refit's fit
    # (or the initial flat 0 if no refit has succeeded yet)
  }
  w[[i]] <- last_exposure
}

book <- rstrat_scaled_ew_book(panel, w)
rstrat_write_returns(opts$out, book$dates, book$returns)
if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, book$weights_list)
}
