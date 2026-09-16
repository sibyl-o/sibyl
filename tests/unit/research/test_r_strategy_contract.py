"""Exercise the real R wire writers: invalid results must not become valid books."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path

import pytest

R_DIR = Path(__file__).resolve().parents[3] / "r_strategies"


@pytest.fixture(scope="module", autouse=True)
def _require_r_packages() -> None:
    if shutil.which("Rscript") is None:
        pytest.skip("Rscript unavailable")
    result = subprocess.run(
        [
            "Rscript",
            "--vanilla",
            "-e",
            'quit(status=if(all(vapply(c("nanoparquet","jsonlite"), '
            "requireNamespace, logical(1), quietly=TRUE))) 0 else 1)",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        pytest.skip("nanoparquet/jsonlite unavailable")


def _run_r(body: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "Rscript",
            "--vanilla",
            "-e",
            f"source({json.dumps(str(R_DIR / '_common.R'))}); {body}",
            *args,
        ],
        env={**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("dates", "returns"),
    [
        ('c("2026-01-01", "2026-01-02")', "c(.01, NaN)"),
        ('c("2026-01-01", "2026-01-02")', "c(.01, Inf)"),
        ('c("2026-01-01", "2026-01-02")', "c(.01, -Inf)"),
        ('c("2026-01-01", "2026-01-02")', "c(.01, NA_real_)"),
        ('c("2026-01-01", "2026-01-02")', "c(.01)"),
        ('c("2026-01-01")', "c(.01, .02)"),
        ('c("2026-01-01", "2026-01-01")', "c(.01, .02)"),
        ('c("2026-01-02", "2026-01-01")', "c(.01, .02)"),
        ('c("2026-02-30")', "c(.01)"),
        ('c("2026-1-2")', "c(.01)"),
        ('c("2026-01-01", NA_character_)', "c(.01, .02)"),
        ('c("2026-01-01")', 'c("0.01")'),
    ],
)
def test_returns_reject_invalid_series_without_overwriting(tmp_path, dates, returns) -> None:
    out = tmp_path / "returns.jsonl"
    out.write_text("previous vintage\n")
    result = _run_r(
        f"err <- tryCatch({{rstrat_write_returns(commandArgs(TRUE)[1], {dates}, "
        f"{returns}); NULL}}, error=identity); stopifnot(inherits(err, 'error'))",
        str(out),
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text() == "previous vintage\n"


@pytest.mark.parametrize(
    "books",
    [
        'list("2026-01-01"=c(A=.5, B=Inf))',
        'list("2026-01-01"=c(A=.5, B=NA_real_))',
        'list("2026-01-01"=c(A="0.5"))',
        'list("2026-01-01"=c(.5, -.5))',
        'list("2026-01-01"=c(A=.5, A=-.5))',
        'list("2026-01-01"=setNames(c(.5, -.5), c("A", "")))',
        'list("2026-01-01"=c(A=.5), "2026-01-01"=c(A=.4))',
        'list("2026-01-02"=c(A=.5), "2026-01-01"=c(A=.4))',
        'list("2026-02-30"=c(A=.5))',
        "list(c(A=.5))",
    ],
)
def test_weights_reject_invalid_books_without_overwriting(tmp_path, books) -> None:
    out = tmp_path / "weights.jsonl"
    out.write_text("previous vintage\n")
    result = _run_r(
        f"err <- tryCatch({{rstrat_write_weights(commandArgs(TRUE)[1], {books}); "
        "NULL}, error=identity); stopifnot(inherits(err, 'error'))",
        str(out),
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text() == "previous vintage\n"


def test_flat_book_is_json_object(tmp_path) -> None:
    out = tmp_path / "weights.jsonl"
    result = _run_r(
        'rstrat_write_weights(commandArgs(TRUE)[1], list("2026-01-01"=numeric(0)))',
        str(out),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text()) == {"date": "2026-01-01", "weights": {}}


def test_writers_preserve_small_numbers_and_empty_success(tmp_path) -> None:
    returns = tmp_path / "returns.jsonl"
    weights = tmp_path / "weights.jsonl"
    empty = tmp_path / "empty.jsonl"
    result = _run_r(
        "p <- commandArgs(TRUE); x <- 1.23456789012345e-12; "
        'rstrat_write_returns(p[1], as.Date("2026-01-01"), x); '
        'rstrat_write_weights(p[2], list("2026-01-01"=c(A=x))); '
        "rstrat_write_returns(p[3], as.Date(character(0)), numeric(0))",
        str(returns),
        str(weights),
        str(empty),
    )
    assert result.returncode == 0, result.stderr
    expected = 1.23456789012345e-12
    assert math.isclose(json.loads(returns.read_text())["return"], expected, rel_tol=2e-15)
    assert math.isclose(json.loads(weights.read_text())["weights"]["A"], expected, rel_tol=2e-15)
    assert empty.read_text() == ""


@pytest.mark.parametrize(
    "args",
    [
        ("--as-of", "2026-02-30", "--out", "out.jsonl"),
        ("--as-of", "2026-1-2", "--out", "out.jsonl"),
        ("--as-of", "2026-01-01", "--out"),
        ("--as-of", "2026-01-01", "--out", "--weights-out", "weights.jsonl"),
        ("--as-of", "2026-01-01", "--out", "out.jsonl", "--weights-out"),
        ("--as-of", "2026-01-01", "--out", "out.jsonl", "--typo", "value"),
    ],
)
def test_parser_rejects_invalid_dates_and_flag_values(tmp_path, args) -> None:
    result = _run_r("rstrat_parse_args()", *args, "--data-dir", str(tmp_path))
    assert result.returncode != 0, result.stdout


def test_parser_rejects_missing_data_directory(tmp_path) -> None:
    result = _run_r(
        "rstrat_parse_args()",
        "--as-of",
        "2026-01-01",
        "--out",
        str(tmp_path / "out.jsonl"),
        "--data-dir",
        str(tmp_path / "missing"),
    )
    assert result.returncode != 0, result.stdout


def test_parser_accepts_standard_invocation(tmp_path) -> None:
    result = _run_r(
        "opts <- rstrat_parse_args(); stopifnot(opts$as_of == '2026-01-01')",
        "--as-of",
        "2026-01-01",
        "--out",
        str(tmp_path / "out.jsonl"),
        "--data-dir",
        str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
