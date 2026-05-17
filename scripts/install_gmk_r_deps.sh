#!/usr/bin/env bash
# Install the 6 R packages found missing on gmk during the 2026-05-17
# dependency audit (see .claude/handoff/2026-05-17/gmk-investigation.md).
#
# Heavy — `brms` pulls in Stan model templates. Allow ~10 min compile.
# All packages installed from CRAN by default; baseballr + nflfastR also
# on CRAN. tidyverse pulls in dplyr automatically (so installing tidyverse
# alone covers both).
#
# PREREQUISITE — system libs (one-time per host, needs sudo):
#
#   sudo apt-get install -y \
#     libuv1-dev cmake pandoc \
#     libfontconfig1-dev libfreetype-dev libx11-dev \
#     libharfbuzz-dev libfribidi-dev libtiff-dev libjpeg-dev
#
# Found the hard way 2026-05-17:
#   libuv1-dev          → required by `fs` (which is a Depends of tidyverse)
#   cmake               → fallback for `fs` if libuv-dev not present
#   pandoc              → required by `knitr`/`rmarkdown`/`reprex`
#   libfontconfig1-dev  → required by `systemfonts`
#   libfreetype-dev     → required by `textshaping`, `ragg`
#                         (Debian trixie+ name; older releases use libfreetype6-dev)
#   libx11-dev          → required by `clipr`
#   libharfbuzz-dev     → required by `textshaping` (hb-ft.h)
#   libfribidi-dev      → required by `textshaping` (companion to harfbuzz)
#   libtiff-dev libjpeg-dev → required by `ragg` for raster output
#
# Without these system libs the R install will get partway through and
# fail mid-batch — leaving the renv library in a half-installed state.
#
# Usage (from Mac, after the apt prereqs are in place):
#   ssh gmk bash -s < scripts/install_gmk_r_deps.sh
#
# Or run directly on gmk:
#   bash /home/sibyl/sibyl/scripts/install_gmk_r_deps.sh
#
# Idempotent — re-running skips already-installed packages.
set -euo pipefail

cd /home/sibyl/sibyl 2>/dev/null || cd "$(dirname "$0")/.."

echo "═══ Installing missing R packages on $(hostname) ═══"
echo "→ baseballr, brms, loo, nflfastR, tidyverse (brings dplyr)"
echo

# Use the renv project library so it's discoverable by all sibyl R scripts.
# Two args: repos= for CRAN mirror, lib= falls back to .libPaths()[1].
Rscript - <<'EOF'
options(repos = c(CRAN = "https://cloud.r-project.org"))

pkgs_to_install <- c("tidyverse", "baseballr", "brms", "loo", "nflfastR")
# dplyr is installed by tidyverse — no separate entry needed.

for (p in pkgs_to_install) {
  if (requireNamespace(p, quietly = TRUE)) {
    cat(sprintf("✓ %-12s already installed (%s)\n", p, packageVersion(p)))
    next
  }
  cat(sprintf("→ installing %s …\n", p))
  install.packages(p, dependencies = TRUE)
  if (requireNamespace(p, quietly = TRUE)) {
    cat(sprintf("✓ %-12s installed (%s)\n", p, packageVersion(p)))
  } else {
    cat(sprintf("✗ %-12s FAILED — see script header for required system libs (sudo apt install)\n", p))
    quit(status = 1)
  }
}

cat("\n── final state ──\n")
for (p in c("arrow","baseballr","brms","cmdstanr","DBI","dplyr","jsonlite",
            "loo","nflfastR","nflreadr","posterior","RPostgres","tidyverse")) {
  cat(sprintf("  %-12s %s\n", p,
              if (requireNamespace(p, quietly = TRUE))
                as.character(packageVersion(p)) else "MISSING"))
}
EOF

echo
echo "═══ Done. Re-run 'uv run sibyl audit pipeline' or trigger MLB/NFL ingest to verify. ═══"
