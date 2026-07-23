"""Tests for the R-strategy harness (run + loud-failure + tournament scoring).

These exercise the subprocess path with tiny package-free fake R scripts, so they
need only ``Rscript`` on PATH (no specialist packages). They skip cleanly where R
is absent — the harness's own contract is that a missing R surfaces as ok=False,
which is covered by ``test_missing_rscript_binary`` without needing R installed.
"""

from __future__ import annotations

import shutil
import textwrap
from pathlib import Path

import pytest

from sibyl.research.r_strategy_runner import (
    run_r_strategy,
    score_r_strategy,
)

_HAVE_RSCRIPT = shutil.which("Rscript") is not None
_needs_r = pytest.mark.skipif(not _HAVE_RSCRIPT, reason="Rscript not on PATH")


def _write_script(path: Path, body: str) -> str:
    path.write_text(textwrap.dedent(body))
    return str(path)


def test_missing_rscript_binary(tmp_path) -> None:
    # No R required: a bogus interpreter path is reported loudly, not silently.
    result = run_r_strategy(
        str(tmp_path / "noop.R"),
        as_of="2026-01-01",
        out_path=str(tmp_path / "out.jsonl"),
        rscript="/definitely/not/a/real/rscript",
    )
    assert result.ok is False
    assert result.n_returns == 0
    assert "not found" in (result.error or "")


@_needs_r
def test_run_emits_returns(tmp_path) -> None:
    script = _write_script(
        tmp_path / "fake.R",
        """
        args <- commandArgs(trailingOnly = TRUE)
        out <- args[which(args == "--out") + 1]
        writeLines(c(
          '{"date":"2026-01-01","return":0.01}',
          '{"date":"2026-01-02","return":-0.02}',
          '{"date":"2026-01-03","return":0.015}'
        ), out)
        """,
    )
    result = run_r_strategy(script, "2026-01-03", str(tmp_path / "out.jsonl"))
    assert result.ok is True
    assert result.n_returns == 3


@_needs_r
def test_nonzero_exit_is_loud_failure(tmp_path) -> None:
    script = _write_script(
        tmp_path / "boom.R",
        """
        stop("intentional failure")
        """,
    )
    result = run_r_strategy(script, "2026-01-01", str(tmp_path / "out.jsonl"))
    assert result.ok is False
    assert "intentional failure" in (result.error or "")


@_needs_r
def test_missing_package_is_named(tmp_path) -> None:
    script = _write_script(
        tmp_path / "needs_pkg.R",
        """
        library(sibyl_definitely_not_installed_pkg)
        """,
    )
    result = run_r_strategy(script, "2026-01-01", str(tmp_path / "out.jsonl"))
    assert result.ok is False
    assert "missing R package" in (result.error or "")


@_needs_r
def test_score_returns_roundresult(tmp_path) -> None:
    script = _write_script(
        tmp_path / "fake.R",
        """
        args <- commandArgs(trailingOnly = TRUE)
        out <- args[which(args == "--out") + 1]
        writeLines(c(
          '{"date":"2026-01-01","return":0.012}',
          '{"date":"2026-01-02","return":0.004}',
          '{"date":"2026-01-03","return":0.009}',
          '{"date":"2026-01-04","return":-0.003}'
        ), out)
        """,
    )
    rr = score_r_strategy(
        script,
        challenger_name="fake_strat",
        as_of="2026-01-04",
        out_path=str(tmp_path / "out.jsonl"),
    )
    assert rr is not None
    assert rr.challenger_name == "fake_strat"
    assert rr.n_observations == 4
    assert rr.ic is not None  # PSR computed


@_needs_r
def test_score_skips_failed_run(tmp_path) -> None:
    script = _write_script(tmp_path / "boom.R", 'stop("nope")\n')
    rr = score_r_strategy(
        script,
        challenger_name="boom",
        as_of="2026-01-01",
        out_path=str(tmp_path / "out.jsonl"),
    )
    assert rr is None  # failed run → no round recorded (not a zero score)


def test_run_passes_weights_out_flag(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class P:
            returncode = 0
            stderr = ""

        return P()

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    monkeypatch.setattr(rr.shutil, "which", lambda _: "/usr/bin/Rscript")
    wpath = str(tmp_path / "w.jsonl")
    res = rr.run_r_strategy("s.R", "2026-07-23", str(tmp_path / "r.jsonl"), weights_out=wpath)
    assert "--weights-out" in captured["cmd"]
    assert wpath in captured["cmd"]
    assert res.weights_path == wpath


def test_no_weights_flag_when_unset(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class P:
            returncode = 0
            stderr = ""

        return P()

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    monkeypatch.setattr(rr.shutil, "which", lambda _: "/usr/bin/Rscript")
    rr.run_r_strategy("s.R", "2026-07-23", str(tmp_path / "r.jsonl"))
    assert "--weights-out" not in captured["cmd"]


def test_load_weights_parses_and_fails_soft(tmp_path):
    from sibyl.research.r_strategy_runner import load_weights

    p = tmp_path / "w.jsonl"
    p.write_text(
        '{"date": "2026-07-01", "weights": {"AAA": 0.5, "BBB": -0.5}}\n'
        '{"date": "2026-07-02", "weights": {"AAA": 0.25, "BBB": -0.25, "CCC": 0.5}}\n'
    )
    ws = load_weights(str(p))
    assert ws[0][0] == "2026-07-01" and ws[0][1]["BBB"] == -0.5
    assert load_weights(str(tmp_path / "absent.jsonl")) == []
    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n")
    assert load_weights(str(bad)) == []
