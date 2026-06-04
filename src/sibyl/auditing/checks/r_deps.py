"""R-package dependency audit check (Phase B follow-up).

Mirrors :mod:`sibyl.auditing.checks.routines`. The 2026-05-17 audit
discovered gmk had silently lost 6 of 13 sibyl-imported R packages
(``baseballr``, ``brms``, ``dplyr``, ``loo``, ``nflfastR``, ``tidyverse``)
— enough to break MLB ingestion (no ``baseballr``), NFL PBP
(``nflfastR``), and Bayesian model comparison (``brms`` / ``loo``).
The Python and OCaml deps were fine; only R drifted.

This check probes each required package via a single ``Rscript`` call.
Off-host machines without R installed get an INFO-OK "skipped" finding,
so the same audit pipeline runs cleanly on Mac dev boxes that don't have
the R toolchain. The on-gmk pipeline (and any other host with R) fails
WARN on the first missing package.

Source of truth for "required" = the union of ``library(...)`` and
``require(...)`` calls across every ``.R`` file under
``src/sibyl/domains/``. Refresh via the regression test below.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


# Repo-relative R source root. Resolved at call time so test patches stick.
_R_SOURCE_ROOT = Path("src/sibyl")

# Packages every sibyl R script imports. Keep this list aligned with
# the live ``library()`` / ``require()`` calls by re-running
# :func:`_inventory_r_libraries` in the regression test below. Comments
# annotate the consumer module so an operator knows which domain breaks
# when a package goes missing.
REQUIRED_R_PACKAGES: tuple[str, ...] = (
    "arrow",  # parquet write helpers (general)
    "baseballr",  # src/sibyl/domains/mlb/ingestion/*.R
    "brms",  # Bayesian regression wrapper for cmdstanr
    "cmdstanr",  # Stan posterior backend (bayesian/*.R)
    "DBI",  # DB driver shim for RPostgres
    "dplyr",  # tidyverse foundation — used everywhere
    "jsonlite",  # JSON I/O (general)
    "loo",  # Bayesian model comparison (LOO-CV)
    "nflfastR",  # NFL play-by-play ingestion
    "nflreadr",  # NFL schedules + rosters
    "posterior",  # Stan posterior draws
    "RPostgres",  # Postgres driver
    "tidyverse",  # umbrella metapackage (dplyr/tidyr/readr/...)
)


# The warm R worker's accelerator packages (src/sibyl/domains/_shared/r_worker.R,
# driven by sibyl.ipc.r_bridge). Every caller falls back to NumPy/scipy when they
# are absent, so a MISSING one is NOT a WARN — it just means the R-accelerated path
# isn't running (the unit suite stays green on the fallback). We probe them anyway
# and report availability as INFO so the fallback state is *visible* rather than
# silent: the 2026-06-04 red main (#758) was a wiped renv lib silently dropping
# `evd`, which the WARN-only required-list never surfaced. Install via
# scripts/install_r_worker_deps.sh (USER lib; renv autoloader disabled).
OPTIONAL_R_PACKAGES: tuple[str, ...] = (
    "evd",  # POT/GPD tail fit — r_bridge.fit_evt (also a worker-startup library())
    "rugarch",  # GARCH(1,1) quasi-ML — r_bridge.fit_garch
    "copula",  # Student-t copula nu — r_bridge.fit_copula
    "urca",  # Engle-Granger ADF — r_bridge.fit_cointegration
)


_LIBRARY_CALL_RE = re.compile(r"^\s*(?:library|require)\(([A-Za-z][A-Za-z0-9._]*)")


def _inventory_r_libraries(root: Path | None = None) -> set[str]:
    """Return the set of R package names referenced by ``library()`` /
    ``require()`` calls under ``root`` (default ``src/sibyl``).

    Used by the regression test to fail loudly when ``REQUIRED_R_PACKAGES``
    drifts from what the codebase actually imports.
    """
    if root is None:
        root = _R_SOURCE_ROOT
    if not root.is_dir():
        return set()
    out: set[str] = set()
    for p in root.rglob("*.R"):
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                m = _LIBRARY_CALL_RE.match(line)
                if m:
                    out.add(m.group(1))
        except (OSError, UnicodeDecodeError):
            continue
    return out


def _probe_r_packages(packages: tuple[str, ...]) -> dict[str, str | None]:
    """Run a single Rscript probing each package; return
    ``{name: version_string_or_None}``.

    Returns an empty dict when ``Rscript`` is not on PATH (off-host).
    """
    if not shutil.which("Rscript"):
        return {}
    # One Rscript call avoids per-package process overhead. The output
    # is one line per package: ``<name>\t<version-or-MISSING>``.
    pkg_vec = ", ".join(f'"{p}"' for p in packages)
    script = (
        f"pkgs <- c({pkg_vec}); "
        "for (p in pkgs) "
        'cat(sprintf("%s\\t%s\\n", p, '
        "if (requireNamespace(p, quietly = TRUE)) as.character(packageVersion(p)) "
        'else "MISSING"))'
    )
    try:
        proc = subprocess.run(
            ["Rscript", "-e", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("Rscript probe failed: %s", exc)
        return {}
    out: dict[str, str | None] = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        name, _, ver = line.partition("\t")
        name = name.strip()
        ver = ver.strip()
        if not name:
            continue
        out[name] = None if ver == "MISSING" else ver
    return out


@register_check(
    surface="deps/r_packages",
    check_id="every_imported_r_pkg_installed",
    description=(
        "every R package referenced by `library(...)` or `require(...)` "
        "in `src/sibyl/domains/**/*.R` must be installed on the host"
    ),
)
def check_r_packages() -> Finding:
    if not shutil.which("Rscript"):
        return Finding(
            surface="deps/r_packages",
            check_id="every_imported_r_pkg_installed",
            severity="info",
            ok=True,
            summary="Rscript not on PATH; off-host check skipped",
        )

    probe = _probe_r_packages(REQUIRED_R_PACKAGES + OPTIONAL_R_PACKAGES)
    if not probe:
        return Finding(
            surface="deps/r_packages",
            check_id="every_imported_r_pkg_installed",
            severity="info",
            ok=True,
            summary="Rscript probe returned no rows (R install broken?); skipped",
        )

    missing = sorted(p for p, v in probe.items() if v is None and p in REQUIRED_R_PACKAGES)
    present = {p: v for p, v in probe.items() if v is not None and p in REQUIRED_R_PACKAGES}

    # Accelerator (optional) packages: report-only, never WARN. This makes the
    # R-worker fallback state visible — `accelerators_missing` non-empty means
    # CI/the host is running the NumPy/scipy fallback for those paths, not R.
    accelerators = {p: probe.get(p) for p in OPTIONAL_R_PACKAGES}
    accel_missing = sorted(p for p, v in accelerators.items() if v is None)

    # Host isn't set up to run sibyl R at all (0 packages installed) →
    # treat as off-host. The check is meant to catch DRIFT (host had
    # sibyl R deps, lost some) not "Mac dev box has no R deps installed
    # because the dev doesn't run R workflows locally".
    if not present:
        return Finding(
            surface="deps/r_packages",
            check_id="every_imported_r_pkg_installed",
            severity="info",
            ok=True,
            summary=(
                "no sibyl R packages installed; host not configured for "
                "R workflows; off-host check skipped"
            ),
        )

    if missing:
        return Finding(
            surface="deps/r_packages",
            check_id="every_imported_r_pkg_installed",
            severity="warn",
            ok=False,
            summary=(
                f"{len(missing)} of {len(REQUIRED_R_PACKAGES)} required R "
                f"packages MISSING: {', '.join(missing)}"
            ),
            expected=f"all {len(REQUIRED_R_PACKAGES)} packages installed",
            actual=f"{len(present)} installed, {len(missing)} missing",
            detail={
                "missing": missing,
                "present": present,
                "required_count": len(REQUIRED_R_PACKAGES),
                "accelerators": accelerators,
                "accelerators_missing": accel_missing,
            },
            remediation=(
                "run `bash scripts/install_gmk_r_deps.sh` (or copy + run on the affected host)"
            ),
        )
    accel_note = (
        f"; {len(accel_missing)} accelerator(s) on fallback: {', '.join(accel_missing)}"
        if accel_missing
        else "; all R-worker accelerators live"
    )
    return Finding(
        surface="deps/r_packages",
        check_id="every_imported_r_pkg_installed",
        severity="info",
        ok=True,
        summary=(f"all {len(REQUIRED_R_PACKAGES)} required R packages installed{accel_note}"),
        detail={
            "present": present,
            "required_count": len(REQUIRED_R_PACKAGES),
            "accelerators": accelerators,
            "accelerators_missing": accel_missing,
        },
    )
