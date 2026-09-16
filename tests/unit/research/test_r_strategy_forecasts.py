"""Regression tests for causal R-strategy forecasts and tail math."""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RSCRIPT = shutil.which("Rscript")
needs_r = pytest.mark.skipif(RSCRIPT is None, reason="Rscript not on PATH")


def _has_r_package(package: str) -> bool:
    if RSCRIPT is None:
        return False
    proc = subprocess.run(
        [
            RSCRIPT,
            "--vanilla",
            "-e",
            f'quit(status = if (requireNamespace("{package}", quietly = TRUE)) 0 else 1)',
        ],
        capture_output=True,
        text=True,
        timeout=15,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )
    return proc.returncode == 0


needs_redm = pytest.mark.skipif(not _has_r_package("rEDM"), reason="R package rEDM unavailable")


def _run_r(tmp_path: Path, strategy: str, body: str) -> subprocess.CompletedProcess[str]:
    """Evaluate one real top-level function from a strategy without running its CLI."""
    harness = tmp_path / "forecast_regression.R"
    harness.write_text(
        textwrap.dedent(
            f"""
            strategy_path <- commandArgs(trailingOnly = TRUE)[1]
            load_strategy_function <- function(name) {{
              expressions <- parse(file = strategy_path)
              for (expression in expressions) {{
                if (is.call(expression) &&
                    identical(expression[[1]], as.name("<-")) &&
                    identical(expression[[2]], as.name(name))) {{
                  eval(expression, envir = .GlobalEnv)
                  return(invisible(NULL))
                }}
              }}
              stop(sprintf("top-level function %s not found", name))
            }}

            {body}
            """
        )
    )
    return subprocess.run(
        [str(RSCRIPT), "--vanilla", str(harness), str(REPO_ROOT / "r_strategies" / strategy)],
        capture_output=True,
        text=True,
        timeout=60,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
    )


@needs_redm
def test_edm_embedding_selection_does_not_read_beyond_known_boundary(tmp_path: Path) -> None:
    """Changing only row 505 cannot alter E selected with data known through row 504."""
    proc = _run_r(
        tmp_path,
        "edm_nonlinear.R",
        """
        suppressMessages(library(rEDM))
        load_strategy_function("select_embedding_dimension")

        set.seed(4242)
        data <- data.frame(time = 1:700, ret = rnorm(700, 0, 0.01))
        perturbed <- data
        perturbed$ret[505] <- 0.5

        # Positive control: the legacy full-frame/pred-through-504 call reads
        # row 505 as a Tp=1 target, and this fixture detects the resulting leak.
        legacy_select_e <- function(frame) {
          result <- rEDM::EmbedDimension(
            dataFrame = frame,
            lib = "1 378",
            pred = "379 504",
            maxE = 8L,
            Tp = 1L,
            columns = "ret",
            target = "ret",
            showPlot = FALSE
          )
          as.integer(result$E[which.max(result$rho)])
        }
        if (identical(legacy_select_e(data), legacy_select_e(perturbed))) {
          stop("fixture no longer detects the legacy future-target leak")
        }

        select_e <- function(frame) {
          select_embedding_dimension(
            data_frame = frame,
            w_start = 1L,
            lib_search_end = 378L,
            known_end = 504L,
            max_e = 8L
          )
        }

        before <- select_e(data)
        after <- select_e(perturbed)

        if (length(before) != 1L || !is.finite(before) ||
            !identical(before, as.integer(before)) || before < 1L || before > 8L) {
          stop(sprintf("expected a valid selected E in [1, 8], got E=%s", before))
        }
        if (!identical(after, before)) {
          stop(sprintf("future row changed selected E from %s to %s", before, after))
        }
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@needs_r
def test_evt_gpd_var_uses_exceedance_frequency_in_exponential_limit(tmp_path: Path) -> None:
    """The xi=0 POT quantile uses (nu / n) / p, giving 5.667675% VaR."""
    proc = _run_r(
        tmp_path,
        "evt_tail_managed.R",
        """
        load_strategy_function("gpd_var")
        fitted_shape <- 0
        fevd <- function(...) {
          list(results = list(par = c(scale = 0.02, shape = fitted_shape)))
        }

        # Default type-7 quantile is exactly 0.01, with 26 strict exceedances.
        losses <- c(rep(0.001, 226), rep(0.011, 26))
        actual <- gpd_var(losses, 0.01)
        expected <- 0.05667675
        if (!is.finite(actual) || abs(actual - expected) > 1e-8) {
          stop(sprintf("expected %.8f, got %.8f", expected, actual))
        }
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@needs_r
def test_evt_gpd_var_is_continuous_around_zero_shape(tmp_path: Path) -> None:
    """Small positive and negative shapes converge to the exponential limit."""
    proc = _run_r(
        tmp_path,
        "evt_tail_managed.R",
        """
        load_strategy_function("gpd_var")
        fitted_shape <- 0
        fevd <- function(...) {
          list(results = list(par = c(scale = 0.02, shape = fitted_shape)))
        }
        losses <- c(rep(0.001, 226), rep(0.011, 26))

        fitted_shape <- -1e-5
        below <- gpd_var(losses, 0.01)
        fitted_shape <- 0
        at_zero <- gpd_var(losses, 0.01)
        fitted_shape <- 1e-5
        above <- gpd_var(losses, 0.01)

        expected <- c(0.05667621, 0.05667675, 0.05667730)
        actual <- c(below, at_zero, above)
        if (!isTRUE(all.equal(actual, expected, tolerance = 1e-7))) {
          stop(sprintf("discontinuous near xi=0: %s", paste(actual, collapse = ", ")))
        }
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
