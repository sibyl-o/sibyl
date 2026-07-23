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


def test_cost_model_with_weights():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d1", 0.010), ("d2", 0.020), ("d3", -0.005)]
    weights = [
        ("d1", {"A": 0.5, "B": -0.5}),  # entry: turnover 0.5
        ("d2", {"A": 0.25, "B": -0.25, "C": 0.5}),  # 0.5*(0.25+0.25+0.5)=0.5
    ]
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # d1: no weight date precedes it → uncharged.
    assert net[0] == 0.010
    # d2 follows w[d1] (entry): 0.020 − 0.5×10/1e4 = 0.0195
    assert abs(net[1] - 0.0195) < 1e-12
    # d3 follows w[d2]: −0.005 − 0.5×10/1e4 = −0.0055
    assert abs(net[2] - (-0.0055)) < 1e-12


def test_cost_model_gap_accumulates_all_pending_turnover():
    """PANEL FINDING (3 legs): several weight dates inside one return gap
    (exactly what halt-gap-dropped days produce) must ALL land on the next
    return row — the charge-only-the-latest walker stranded the rest."""
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d3", 0.020)]
    weights = [("d1", {"A": 1.0}), ("d2", {"A": 0.0, "B": 1.0})]
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # entry 0.5 + full swap 1.0 = 1.5 turnover → 0.020 − 1.5×10/1e4 = 0.0185
    assert abs(net[0] - 0.0185) < 1e-12


def test_cost_model_duplicate_weight_dates_accumulate():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d2", 0.010)]
    weights = [("d1", {"A": 1.0}), ("d1", {"A": 0.0})]  # two books, one date
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # entry 0.5 + reversal 0.5 = 1.0 turnover → 0.010 − 1.0×10/1e4 = 0.009
    assert abs(net[0] - 0.009) < 1e-12


def test_cost_model_trailing_weight_uncharged():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d2", 0.010)]
    weights = [("d1", {"A": 1.0}), ("d3", {"A": 0.0})]  # d3 after last return
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    assert abs(net[0] - (0.010 - 0.5 * 10 / 1e4)) < 1e-12  # only d1 charged


def test_cost_model_without_weights_flat_drag():
    from sibyl.research.r_strategy_runner import apply_cost_model

    net = apply_cost_model(
        [("d1", 0.01), ("d2", 0.01)], [], cost_bps=5.0, assumed_daily_turnover=0.25
    )
    drag = 0.25 * 5.0 / 1e4
    assert all(abs(n - (0.01 - drag)) < 1e-12 for n in net)


def test_zero_cost_is_bit_identical_gross(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    out = tmp_path / "r.jsonl"
    out.write_text('{"date":"d1","return":0.01}\n{"date":"d2","return":0.02}\n')
    monkeypatch.setattr(
        rr,
        "run_r_strategy",
        lambda *a, **k: rr.RStrategyResult(name="x", returns_path=str(out), n_returns=2, ok=True),
    )
    r_gross = rr.score_r_strategy("s.R", challenger_name="x", as_of="2026-07-23", out_path=str(out))
    r_net0 = rr.score_r_strategy(
        "s.R",
        challenger_name="x",
        as_of="2026-07-23",
        out_path=str(out),
        cost_bps=0.0,
        assumed_daily_turnover=0.25,
    )
    assert r_gross.ic == r_net0.ic  # cost_bps=0 → no drag regardless of turnover default
