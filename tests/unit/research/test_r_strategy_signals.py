"""Behavioral regressions for signal and return math in parsed R strategies."""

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


def _rssa_available() -> bool:
    if RSCRIPT is None:
        return False
    proc = subprocess.run(
        [
            str(RSCRIPT),
            "--vanilla",
            "-e",
            'quit(status = if (requireNamespace("Rssa", quietly = TRUE)) 0 else 1)',
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": os.environ["PATH"]},
        check=False,
    )
    return proc.returncode == 0


needs_rssa = pytest.mark.skipif(not _rssa_available(), reason="Rscript or Rssa package unavailable")


def _run_strategy_r(tmp_path: Path, strategy: str, body: str) -> subprocess.CompletedProcess[str]:
    """Evaluate selected parsed expressions from a production R strategy."""
    harness = tmp_path / f"{Path(strategy).stem}_signal_regression.R"
    harness.write_text(
        textwrap.dedent(
            f"""
            strategy_path <- commandArgs(trailingOnly = TRUE)[1]
            strategy_expressions <- parse(file = strategy_path)

            load_strategy_objects <- function(names) {{
              for (expression in strategy_expressions) {{
                if (!is.call(expression) ||
                    !identical(expression[[1]], as.name("<-")) ||
                    !is.symbol(expression[[2]])) next
                target <- as.character(expression[[2]])
                if (target %in% names) eval(expression, envir = .GlobalEnv)
              }}
              missing <- names[!vapply(names, exists, logical(1), envir = .GlobalEnv,
                                       inherits = FALSE)]
              if (length(missing)) stop(sprintf("top-level objects not found: %s",
                                                paste(missing, collapse = ", ")))
            }}

            load_strategy_loop <- function(iterator) {{
              for (expression in strategy_expressions) {{
                if (is.call(expression) &&
                    identical(expression[[1]], as.name("for")) &&
                    identical(expression[[2]], as.name(iterator))) return(expression)
              }}
              stop(sprintf("top-level for-loop over %s not found", iterator))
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
        check=False,
    )


@needs_r
@pytest.mark.parametrize(
    ("position", "cumulative_mispricing", "expected"),
    [(1, -1.0, 0.015), (-1, 1.0, -0.015)],
)
def test_copula_pair_return_is_normalized_across_both_legs(
    tmp_path: Path,
    position: int,
    cumulative_mispricing: float,
    expected: float,
) -> None:
    """A +2%/-1% held pair earns +/-1.5% at unit gross exposure."""
    proc = _run_strategy_r(
        tmp_path,
        "copula_pairs.R",
        f"""
        trading_loop <- load_strategy_loop("t")
        n <- 1L
        first_refit <- 2L
        mat <- matrix(c(0.02, -0.01), nrow = 1L)
        port <- numeric(n)
        active <- list(list(
          x = 1L, y = 2L, cop = NULL, Fx = identity, Fy = identity,
          C = {cumulative_mispricing}, pos = {position}L
        ))
        OPEN_THRESHOLD <- 1.0
        clamp01 <- identity
        mispricing <- function(...) 0.0

        eval(trading_loop, envir = .GlobalEnv)
        expected <- {expected}
        if (!isTRUE(all.equal(port[[1]], expected, tolerance = 1e-12))) {{
          stop(sprintf("expected %.6f gross-normalized return, got %.6f",
                       expected, port[[1]]))
        }}
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@needs_r
def test_copula_multiple_pairs_share_one_unit_of_total_gross_exposure(tmp_path: Path) -> None:
    """Two profitable spreads with raw P&L 3% and 5% produce a 2% book return."""
    proc = _run_strategy_r(
        tmp_path,
        "copula_pairs.R",
        """
        trading_loop <- load_strategy_loop("t")
        n <- 1L
        first_refit <- 2L
        mat <- matrix(c(0.02, -0.01, -0.02, 0.03), nrow = 1L)
        port <- numeric(n)
        active <- list(
          list(x = 1L, y = 2L, cop = NULL, Fx = identity, Fy = identity,
               C = -1.0, pos = 1L),
          list(x = 3L, y = 4L, cop = NULL, Fx = identity, Fy = identity,
               C = 1.0, pos = -1L)
        )
        OPEN_THRESHOLD <- 1.0
        clamp01 <- identity
        mispricing <- function(...) 0.0

        eval(trading_loop, envir = .GlobalEnv)
        expected <- 0.02
        if (!isTRUE(all.equal(port[[1]], expected, tolerance = 1e-12))) {
          stop(sprintf("expected %.6f total-gross-normalized return, got %.6f",
                       expected, port[[1]]))
        }
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@needs_rssa
@pytest.mark.parametrize(("history_position", "seed"), [(252, 5), (200, 2)])
def test_ssa_signal_is_invariant_to_log_price_origin(
    tmp_path: Path, history_position: int, seed: int
) -> None:
    """Equivalent cumulative-return histories select the same full/fallback signal."""
    proc = _run_strategy_r(
        tmp_path,
        "ssa_trend.R",
        f"""
        if (!requireNamespace("Rssa", quietly = TRUE)) stop("Rssa unavailable")
        load_strategy_objects(c(
          "SSA_WINDOW_FULL", "SSA_L_FULL", "SSA_WINDOW_FLOOR", "SSA_NEIG",
          "SLOPE_TAIL", "ssa_trend_signal"
        ))

        set.seed({seed})
        log_price <- cumsum(rnorm(300L, 0.0001, 0.01))
        original <- ssa_trend_signal(log_price, {history_position}L)
        shifted <- ssa_trend_signal(log_price + 1.0, {history_position}L)
        valid_signal <- function(signal) {{
          length(signal) == 1L && is.finite(signal) && signal %in% c(0.0, 1.0)
        }}
        if (!valid_signal(original) || !valid_signal(shifted) ||
            !identical(original, shifted)) {{
          stop(sprintf("origin changed signal at pos {history_position}: %s versus %s",
                       original, shifted))
        }}
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@needs_rssa
def test_ssa_signal_does_not_read_future_tail_past_position(tmp_path: Path) -> None:
    """Changing observations after pos cannot alter the fallback-window signal."""
    proc = _run_strategy_r(
        tmp_path,
        "ssa_trend.R",
        """
        if (!requireNamespace("Rssa", quietly = TRUE)) stop("Rssa unavailable")
        load_strategy_objects(c(
          "SSA_WINDOW_FULL", "SSA_L_FULL", "SSA_WINDOW_FLOOR", "SSA_NEIG",
          "SLOPE_TAIL", "ssa_trend_signal"
        ))

        set.seed(2)
        log_price <- cumsum(rnorm(300L, 0.0001, 0.01))
        changed_future <- log_price
        changed_future[201:300] <- changed_future[201:300] + seq_len(100L) * 1000
        original <- ssa_trend_signal(log_price, 200L)
        altered <- ssa_trend_signal(changed_future, 200L)
        valid_signal <- function(signal) {
          length(signal) == 1L && is.finite(signal) && signal %in% c(0.0, 1.0)
        }
        if (!valid_signal(original) || !valid_signal(altered) ||
            !identical(altered, original)) {
          stop(sprintf("future tail changed signal: %s versus %s", original, altered))
        }
        """,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
