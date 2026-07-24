#!/usr/bin/env bash
# Install the warm R worker's accelerator packages into the USER R library.
#
# Context — two different R libraries on gmk:
#   • renv PROJECT library (`renv/library/...`, gitignored) — what the gmk
#     *services* and ingestion R scripts use (renv active via .Rprofile).
#     Provisioned by scripts/install_gmk_r_deps.sh.
#   • USER library (`$R_LIBS_USER`, e.g. ~/R/x86_64-pc-linux-gnu-library/4.6)
#     — shared by all `sibyl`-user processes, NOT wiped by `git clean`. This
#     is what the R worker resolves against in CI, because ci.yml's `test`
#     job sets `RENV_CONFIG_AUTOLOADER_ENABLED=FALSE` (the project renv lib is
#     wiped on every checkout, so CI bypasses renv and uses the user lib).
#     See issue #758.
#
# This script populates the USER lib with the worker's deps so the
# R-accelerated paths (CVaR-EVT, GARCH, copula tails, cointegration) actually
# RUN in CI instead of silently falling back to NumPy/scipy. Without it the
# unit suite is green but never exercises the R worker handlers.
#
# `sibyl.ipc.r_bridge` → `src/sibyl/domains/_shared/r_worker.R` needs:
#   jsonlite  — JSON-RPC channel        (startup, library())
#   evd       — POT/GPD tail fit, fit_evt(startup, library())
#   rugarch   — GARCH(1,1) quasi-ML, fit_garch     (require, optional)
#   copula    — Student-t copula nu, fit_copula    (require, optional)
#   urca      — Engle-Granger ADF, fit_cointegration (require, optional)
#
# PREREQUISITE — system libs (one-time per host, needs sudo):
#   sudo apt-get install -y libgsl-dev    # copula links against GSL
# (gmk already has libgsl-dev 2.8 as of 2026-06-04.)
#
# Usage — from Mac:   ssh gmk bash -s < scripts/install_r_worker_deps.sh
#         on gmk:     bash /home/sibyl/sibyl/scripts/install_r_worker_deps.sh
#
# Idempotent — already-installed packages are skipped. Heavy: rugarch +
# copula are source compiles (~10-20 min on a cold user lib).
set -euo pipefail

# Force the USER library, NOT the project renv library — match how CI spawns
# the worker (renv autoloader disabled). renv's .Rprofile would otherwise
# redirect install.packages() into the gitignored project lib that CI ignores.
export RENV_CONFIG_AUTOLOADER_ENABLED=FALSE

echo "═══ Installing R worker accelerator deps into the USER lib on $(hostname) ═══"

Rscript - <<'EOF'
# Dated Posit Package Manager snapshot, not the rolling CRAN mirror —
# reproducibility for the whole dependency CLOSURE (wave-2 P0 T14). A bare
# version pin (versions <- c(...) below) only fixes the named packages;
# remotes::install_version still resolves each package's OWN dependencies
# against whatever CRAN has *today*, so a transitive dep can drift out from
# under a pinned top-level version on a future host. Snapshotting the repo
# freezes the entire closure to one point in time. Set before the
# remotes::install_version loop (and before remotes itself installs) so both
# paths resolve against the frozen snapshot.
options(repos = c(CRAN = "https://packagemanager.posit.co/cran/2026-07-23"))
target <- .libPaths()[1]
cat(sprintf("target library: %s\n", target))
if (grepl("renv/library", target, fixed = TRUE)) {
  stop("refusing to install: .libPaths()[1] is the renv project lib, not the user lib. ",
       "Run with RENV_CONFIG_AUTOLOADER_ENABLED=FALSE (this script sets it).")
}

# `gsl` (R pkg) is a copula dependency. gmk's SITE-library gsl.so was built
# against an older R ABI and fails to load on R 4.6.0 with
# `undefined symbol: EXTPTR_PTR`, which cascades into "lazy loading failed for
# package 'copula'". Installing a fresh gsl into the USER lib (recompiled against
# the running R) shadows the stale site copy and lets copula load. Keep gsl
# BEFORE copula in this vector so it's present when copula installs.
# Pinned versions — reproducibility for the worker accelerators (#758). These
# match the gmk-tested USER lib (captured 2026-06-11); pinning stops a clean
# re-install (or a fresh host) from silently pulling a *different* CRAN version
# than the one the R-accelerated paths were validated against. Bump
# deliberately. `remotes::install_version` fetches the exact version (from the
# CRAN archive once it's no longer latest). gsl stays BEFORE copula (ABI note).
versions <- c(
  jsonlite = "2.0.0",
  evd      = "2.3.7.1",
  rugarch  = "1.5.5",
  gsl      = "2.1.9",
  copula   = "1.1.7",
  urca     = "1.3.4",
  # R-strategy-suite edges (r_strategies/): EVT, state-space, VECM/Granger, MODWT.
  extRemes = "2.2.1",
  KFAS     = "1.6.0",
  vars     = "1.6.1",
  wavelets = "0.3-0.2",
  # Parquet reader for the R strategies' _common.R (pure C — avoids arrow's
  # multi-minute libarrow source build on a fresh host).
  nanoparquet = "0.5.1",
  # R-strategy suite Wave-1 expansion (r_strategies/, 2026-07-18): 20 new
  # price-only sleeves. These need a C++ toolchain (rmgarch/bsts/stochvol) and
  # gfortran (glasso); gmk already has them. NOTE: depmixS4 was ARCHIVED off
  # CRAN, so the HMM sleeve uses HiddenMarkov (same Gaussian HMM / Baum-Welch).
  HiddenMarkov     = "1.8-14",   # hmm_regime_timing (Gaussian HMM; depmixS4 replacement)
  tsDyn            = "11.0.5.2",  # threshold_ar_router + tvecm_asym_pairs (SETAR/LSTAR/TVECM)
  rmgarch          = "1.4-2",     # dcc_garch_corr_timing (DCC-GARCH)
  bsts             = "0.9.11",    # bsts_trend_timing (Bayesian structural TS)
  stochvol         = "3.2.9",     # stochvol_timing (Bayesian stochastic volatility)
  changepoint      = "2.3",       # changepoint_trend_reset (PELT)
  fracdiff         = "1.5-3",     # frac_diff_longmemory (ARFIMA / GPH)
  nlshrink         = "1.0.1",     # rmt_denoised_minvar (nonlinear covariance shrinkage)
  quadprog         = "1.5-8",     # rmt_denoised_minvar (min-variance QP)
  RMTstat          = "0.3.2",     # pca_residual_reversal (Marchenko-Pastur edge)
  RTransferEntropy = "0.2.21",    # transfer_entropy_leadlag
  quantreg         = "6.1",       # quantile_reg_tail
  pracma           = "2.4.4",     # hurst_regime_switch (hurstexp)
  igraph           = "2.1.4",     # network_centrality_xsec
  glasso           = "1.11",      # network_centrality_xsec (sparse precision matrix)
  # R-strategy suite Wave-2 Phase-1 (r_strategies/, 2026-07-24): 6 of the 7
  # panel-backlog sleeves gated on this package-risk check (T1; VineCopula
  # was DROPPED in panel review, never pinned — see plan T12). MSGARCH and
  # dtwclust are heavy RcppArmadillo(+RcppParallel) source compiles, ~10-20
  # min cold each, same class as rmgarch/bsts above. Rssa is pinned WITHOUT
  # the fftw system dep — its ssa() default decomposition falls back to base
  # eigen/svd, a deliberate pure-R fallback path rather than a new system-lib
  # provisioning step for one sleeve. EMD is used (NOT Rlibeemd) because
  # Rlibeemd links its OWN GSL binding that hits the exact stale-ABI trap the
  # gsl pin above works around for copula — base EMD has no GSL dependency at
  # all. rEDM was the design spec's flagged archival-risk package
  # (depmixS4-class); VERIFIED STILL ON CRAN at this snapshot
  # (available.packages() + the canonical CRAN page both show 1.15.4 as of
  # 2026-07-23/24) — ships normally, T13 is NOT skipped. Swap-protocol if it
  # re-archives later: the edm_nonlinear sleeve (T13) must fail loud-and-skip
  # (never silently degrade to a stub), with a base-R simplex-projection
  # analog as the replacement candidate — do NOT source rEDM from GitHub.
  #
  # GAS is EXCLUDED from this vector (do not add it without re-verifying):
  # it would have been another heavy RcppArmadillo compile like
  # MSGARCH/dtwclust above, but CRAN ARCHIVED it 2025-12-19 (last archived
  # version 0.3.4.1; confirmed via an available.packages() miss against this
  # same snapshot AND the CRAN removal notice at
  # https://cran.r-project.org/package=GAS). gas_higher_moment (T7) is
  # BLOCKED pending an operator decision (install the archived 0.3.4.1
  # tarball off CRAN's Archive/, or retire T7) — this is the ONE genuinely
  # missing package of the 7, NOT rEDM as the design spec anticipated. See
  # docs/runbooks/rstrat_wave2_p1_packages.md for the full verdict table.
  Rssa      = "1.1",      # ssa_trend (T6) — SSA trend extraction
  MSGARCH   = "2.51",     # msgarch_regime (T8) — Markov-switching GARCH, heavy compile
  EMD       = "1.5.9",    # emd_multiscale (T9) — empirical mode decomposition trend
  fastICA   = "1.2-7",    # ica_residual_xsec (T10) — ICA-cleaned residual reversal
  dtwclust  = "6.0.0",    # dtw_pattern (T11) — DTW nearest-neighbor continuation, heavy compile
  rEDM      = "1.15.4"    # edm_nonlinear (T13) — empirical dynamic modeling forecast
)
if (!requireNamespace("remotes", quietly = TRUE)) {
  cat("→ installing remotes (needed for pinned install_version) …\n")
  install.packages("remotes")
}
for (p in names(versions)) {
  want <- versions[[p]]
  if (requireNamespace(p, quietly = TRUE) &&
      identical(as.character(packageVersion(p)), want)) {
    cat(sprintf("✓ %-9s already at pinned %s\n", p, want))
    next
  }
  cat(sprintf("→ installing %s == %s …\n", p, want))
  remotes::install_version(p, version = want, dependencies = TRUE, upgrade = "never")
}

cat("\n── final state (USER lib) ──\n")
ok <- TRUE
for (p in names(versions)) {
  present <- requireNamespace(p, quietly = TRUE)
  ok <- ok && present
  cat(sprintf("  %-9s %s\n", p,
              if (present) as.character(packageVersion(p)) else "MISSING"))
}
if (!ok) {
  cat("\n✗ one or more packages FAILED — check system libs (libgsl-dev for copula).\n")
  quit(status = 1)
}
cat("\n✓ R worker can run the accelerated paths from the user lib.\n")
EOF

echo
echo "═══ Done. Verify with:  uv run sibyl audit pipeline  (deps/r_packages) ═══"
