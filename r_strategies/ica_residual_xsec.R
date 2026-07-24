#!/usr/bin/env Rscript
# Strategy: ICA-cleaned cross-sectional residual reversal (fastICA).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "xsec" note -- NEW hypothesis vs the retired `pca_residual_reversal.R`
# (`r_strategies/retired/pca_residual_reversal.R`, READ-ONLY reference, amnestied
# 2026-07-18; the xsec theme lost that member and this is a genuinely distinct
# entrant, not a rebuild). Both are cross-sectional stat-arb "fade the residual"
# sleeves, but the factor-extraction statistic is fundamentally different:
#   - The retired sleeve (Avellaneda-Lee) extracts PCA eigenportfolios: linear,
#     SECOND-MOMENT directions of maximum cross-sectional VARIANCE from the
#     correlation matrix, with the factor COUNT itself chosen by a
#     Marchenko-Pastur random-matrix threshold (`rstrat_mp_edge`) -- "keep
#     every eigenvalue that stands above the random-matrix noise bulk". Its
#     residual is then modeled as an OU/mean-reverting process and faded via
#     an s-score (entry-banded, `ENTRY_S`).
#   - THIS sleeve extracts fastICA independent components: linear directions
#     chosen to maximize NON-GAUSSIANITY / statistical independence (a
#     HIGHER-MOMENT, non-Gaussian latent-factor criterion -- fundamentally not
#     a covariance-eigenvalue decomposition), with a FIXED `n.comp = 5` factor
#     count (not random-matrix-selected). Its residual is faded directly via a
#     cross-sectional z-score (no OU/s-score modeling, no entry band -- every
#     rebalance trades the full cross-section).
#   Same broad "cross-sectional residual reversal" theme, genuinely distinct
#   factor-recovery mechanism and residual-modeling choice -- not a rebuild.
#
# Complete-case rule (panel-mandated -- fastICA rejects NA): fastICA's C
# backend cannot accept missing values, so each rolling window is restricted
# to names with a FULL ICA_WINDOW-bar finite return history inside that
# window ("complete-case" columns); every other name gets weight 0 this
# rebalance (naturally excluded from that day's book -- see below). If fewer
# than MIN_SURVIVORS = 30 names survive, this window cannot support a
# trustworthy ICA fit -- per the plan ("require >= 30 survivors else flat that
# period"), that entire inter-refit period is UNTRADED: no ICA basis is
# retained (frozen <- NULL, no carry-forward from the prior successful
# refit -- see the refit-cadence paragraph below for why this deliberately
# differs from every other refit-based sleeve in this wave), and every
# decision date until the NEXT refit attempt is skipped entirely (no row
# written -- the reference-sleeve idiom below, not a synthesized flat-0 row).
#
# fastICA call (pinned literally, for reproducibility):
#   fastICA(X, n.comp = 5, alg.typ = "parallel", fun = "logcosh",
#           method = "C")
# X orientation: rows = time (ICA_WINDOW = 126 bars), columns = the
# complete-case names for this window -- i.e. EXACTLY the "rows=time,
# cols=names" orientation `rstrat_panel`'s own `mat` uses, so `Rwin[, survivors]`
# needs no transpose.
#
# Systematic/residual reconstruction -- VERIFIED EMPIRICALLY against the
# installed fastICA 1.2.7 build (not assumed; see the T10 report for the full
# executed trace):
#   fastICA(X, n.comp, method = "C") returns list(X, K, W, A, S) where (X
#   here is fastICA's OWN return field, i.e. the pre-processed/CENTERED input
#   -- `identical` to `scale(X, scale = FALSE)`, confirmed directly) and:
#     S = Xc %*% K %*% W                    (max abs diff vs fastICA's own S: ~1e-15)
#     recon = S %*% A  ==  Xc  EXACTLY when n.comp == ncol(X) (full rank; max
#       abs diff ~1e-15 in the executed check) -- confirming `S %*% A` is
#       precisely fastICA's own centered-data reconstruction formula. With
#       n.comp = 5 < ncol(X) (the production case), `S %*% A` is the LOSSY
#       reconstruction from only the 5 independent components -- i.e. the
#       "systematic" cross-sectional structure this sleeve removes; whatever
#       is left (`Xc - S %*% A`) is the idiosyncratic residual this sleeve
#       fades.
#   REFIT every REFIT_EVERY = 21 bars (compute cost -- an ICA decomposition is
#   not cheap enough to run daily); freeze (mu = column means of the refit
#   window, K, W, A) from that refit. BETWEEN refits, each day's residual is
#   NOT recomputed via a fresh ICA fit -- it is the FROZEN basis applied,
#   out-of-sample, to that day's own single-bar cross-section (the "fresh
#   window tail" -- literally the newest row, since the window itself rolls
#   forward one bar per day but the ICA decomposition of it is NOT
#   recomputed): for a raw return vector x_t (t = the day's own decision date,
#   i.e. panel row i-1) restricted to the frozen names,
#     x_centered = x_t - mu                          (frozen per-name means)
#     s_t        = x_centered %*% K %*% W            (project onto the SAME
#                                                       frozen ICA basis)
#     systematic_t = s_t %*% A                        (frozen-basis reconstruction)
#     residual_t   = x_centered - systematic_t
#   This is exactly fastICA's own in-sample S/A relationship (verified above)
#   applied out-of-sample with FROZEN (mu, K, W, A) instead of a fresh fit --
#   the "frozen mixing matrix... applied to that day's fresh window tail"
#   the plan calls for, made explicit. A name missing its return on an
#   interim day is zero-filled for this one projection (`x_centered[!ok] <-
#   0`, the same zero-fill-for-factor-build convention the retired PCA
#   sleeve uses for its own OLS factor regression) but is then EXCLUDED from
#   the tradable residual (masked back out via `ok`, see below) -- it never
#   contributes to that day's book on the strength of a fabricated value,
#   only (mildly) perturbs the OTHER names' shared systematic-component
#   estimate for that single day when >=80% of the basis is present; sparser
#   days are skipped entirely (no row written).
#
#   On a refit attempt: if fewer than MIN_SURVIVORS names have a complete
#   126-bar window, OR the fastICA fit itself errors, the frozen basis is
#   DROPPED (frozen <- NULL) rather than carrying the PRIOR refit's basis
#   forward. This deliberately differs from every other refit-based sleeve in
#   this wave (T6-T9's "carry the previous exposure forward, never a
#   partial/hand-rolled fallback") -- those sleeves size a SCALAR exposure
#   where "reuse the last known-good scalar" is a coherent choice; this sleeve
#   instead must re-identify a NAMED cross-sectional basis (which names
#   survived, and what K/W/A operate on), and carrying a STALE basis forward
#   across a survivorship-floor failure would silently keep trading names the
#   CURRENT window can no longer support with complete data. The plan's own
#   wording -- "require >= 30 survivors else flat that period" -- reads as a
#   genuine "no trade" verdict for that period, not "reuse the last one", so
#   this sleeve intentionally does not carry forward.
#
# Book: cross-sectional z-score of the residual at t-1 (over the day's
# complete/present names only), NEGATED (fade -- long the most-negative
# residual, short the most-positive), through `rstrat_neutralize_weights`
# (dollar-neutral, gross-normalized to 1). Daily rebalance (the frozen BASIS
# is refit only every 21 bars, but the residual projection -- and hence the
# book -- is recomputed fresh every day from that basis).
#
# Book/return/weights emission mirrors `reference_xsec_reversal.R` EXCEPT the
# interim viability floor is stricter (80% of frozen basis vs reference's ≥5 absolute)
# (per plan instruction -- NOT the `rstrat_scaled_ew_book` timing-sleeve
# idiom used by T5-T9): weights_list is keyed at the DECISION date
# (`all_dates[i-1]`) with the exact book used to realize that date's return;
# a date where no book could be built (window not yet full, refit basis
# unavailable, too few present names, degenerate/zero residual spread) is
# SKIPPED entirely (`next`) -- no row written, no weights_list key -- rather
# than a synthesized flat-0 row. Only a NAME's missing bar on an otherwise
# tradable decision date realizes exactly 0 within the Sigma w*r sum (the
# reference-sleeve "day-t missing-bar" convention), which is what
# "return[t+1] = Sigma w[t]*r[t+1]" head-note in _common.R's own
# `rstrat_scaled_ew_book` documents for every sleeve in this suite.
#
# Determinism -- rstrat_seed() is called immediately after
# rstrat_parse_args(), per the plan ("fastICA random init"). VERIFIED against
# the installed fastICA 1.2.7 source (`print(fastICA)`): when `w.init` is not
# supplied (this sleeve's call never supplies one), the function itself draws
# `w.init <- matrix(rnorm(n.comp^2), n.comp, n.comp)` -- i.e. EVERY fastICA()
# call in this script's refit loop consumes RNG state. Seeding ONCE at the
# top (not per-refit) is sufficient for byte-identical reproduction: for a
# fixed (--as-of, --data-dir) pair the script's instruction sequence --
# hence the exact sequence of `rnorm()` draws across however many refits
# occur -- is itself fully determined, so re-running the identical
# invocation from the same seed reproduces the identical draw sequence and
# therefore identical output. Verify by running this script twice against
# the same synthetic panel and diffing both `--out`/`--weights-out` files
# byte-for-byte (see the T10 report for the executed check).
suppressMessages(library(fastICA))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))
rstrat_seed(opts$as_of, "ica_residual_xsec")   # immediately after parse_args -- fastICA random init

ICA_WINDOW    <- 126L   # rolling return-matrix window ending t-1, bars
REFIT_EVERY   <- 21L    # ICA basis refit cadence, bars
N_COMP        <- 5L     # fixed independent-component count (not MP-selected, unlike the retired PCA sleeve)
MIN_SURVIVORS <- 30L    # complete-case floor per refit window -- below, that period is untraded

# The sleeve's OWN panel -- reference-sleeve idiom (union-aligned return
# matrix; a low min_names sanity floor here, distinct from the ICA-specific
# MIN_SURVIVORS complete-case floor applied per-window below).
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

first_i <- ICA_WINDOW + 1L
if (n < first_i) {
  # Not enough history to form even one 126-bar window -- no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

port <- rep(NA_real_, n)   # reference-sleeve idiom: unset = "no row" (not a flat-0 placeholder)
weights_list <- list()
frozen <- NULL             # NULL until (and unless) a refit succeeds; never carried across a FAILED refit (see header)

for (i in first_i:n) {
  refit_now <- ((i - first_i) %% REFIT_EVERY) == 0L
  if (refit_now) {
    fit <- tryCatch({
      Rwin <- mat[(i - ICA_WINDOW):(i - 1L), , drop = FALSE]        # [ICA_WINDOW x all-names], window ending t-1
      complete <- apply(Rwin, 2, function(col) all(is.finite(col)))  # complete-case columns
      survivors <- which(complete)
      if (length(survivors) < MIN_SURVIVORS) {
        NULL
      } else {
        surv_names <- colnames(mat)[survivors]
        Xw <- Rwin[, survivors, drop = FALSE]                        # [ICA_WINDOW x n_survivors], rows=time cols=names
        ica <- fastICA(Xw, n.comp = N_COMP, alg.typ = "parallel", fun = "logcosh", method = "C")
        list(names = surv_names, mu = colMeans(Xw), K = ica$K, W = ica$W, A = ica$A)
      }
    }, error = function(e) NULL)
    frozen <- fit   # NULL on failure/insufficient survivors -> untraded until the NEXT refit attempt (no carry-forward)
  }
  if (is.null(frozen)) next   # no usable ICA basis this period -> skip (reference-sleeve idiom, no synthesized flat row)

  # --- Daily: project this decision date's own cross-section onto the
  # FROZEN basis (out-of-sample -- see header for the exact math + the
  # empirical verification that this is fastICA's own S/A relationship). ---
  xt_full <- mat[i - 1L, frozen$names]
  ok <- is.finite(xt_full)
  if (sum(ok) < max(2L, ceiling(0.8 * length(frozen$names)))) next   # interim viability: >=80% of the frozen basis must be present — zero-filling a large fraction of the basis inputs contaminates the shared systematic estimate (T10 review); a sparse day is skipped (untraded), not fabricated.

  x_centered <- xt_full - frozen$mu
  x_proj <- x_centered
  x_proj[!ok] <- 0   # zero-fill for the projection matmul only; masked back out via `ok` below (never trades on a fabricated value)
  s <- matrix(x_proj, nrow = 1L) %*% frozen$K %*% frozen$W
  systematic <- as.vector(s %*% frozen$A)
  resid <- x_centered - systematic
  resid_ok <- resid[ok]

  sdv <- sd(resid_ok)
  if (!is.finite(sdv) || sdv <= 0) next   # degenerate/zero cross-sectional spread -- no signal today

  z <- (resid_ok - mean(resid_ok)) / sdv
  w <- rstrat_neutralize_weights(-z)   # fade: long very-negative residual, short very-positive; dollar-neutral, gross=1
  if (is.null(w)) next

  weights_list[[as.character(all_dates[i - 1L])]] <- w
  cur <- mat[i, names(w)]
  realized <- cur
  realized[!is.finite(realized)] <- 0   # missing day-t bar: carry flat, realize 0 (reference-sleeve convention)
  port[i] <- sum(w * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])

if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, weights_list)
}
