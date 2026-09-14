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


def _write_fixture_copy_script(path: Path) -> str:
    """Write a tiny real R child that copies caller-provided JSONL fixtures."""
    return _write_script(
        path,
        """
        args <- commandArgs(trailingOnly = TRUE)
        value_for <- function(flag, required = TRUE) {
          idx <- which(args == flag)
          if (length(idx) == 0) {
            if (required) stop(paste("missing", flag))
            return(NULL)
          }
          args[idx[[1]] + 1]
        }
        out <- value_for("--out")
        if (!file.copy(value_for("--returns-fixture"), out, overwrite = TRUE)) stop("returns copy failed")
        weights_out <- value_for("--weights-out", required = FALSE)
        weights_fixture <- value_for("--weights-fixture", required = FALSE)
        if (!is.null(weights_out) && !is.null(weights_fixture)) {
          if (!file.copy(weights_fixture, weights_out, overwrite = TRUE)) stop("weights copy failed")
        }
        """,
    )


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


def test_subprocess_start_error_is_a_safe_failure(tmp_path) -> None:
    out = tmp_path / "returns.jsonl"
    old_bytes = b'{"date":"2025-01-01","return":0.9}\n'
    out.write_bytes(old_bytes)

    result = run_r_strategy(
        str(tmp_path / "noop.R"),
        as_of="2026-01-01",
        out_path=str(out),
        rscript=str(tmp_path),  # exists, but execve raises a routine OSError
    )

    assert result.ok is False
    assert "failed to start" in (result.error or "")
    assert out.read_bytes() == old_bytes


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


@_needs_r
def test_run_uses_new_staging_files_then_publishes_both_artifacts(tmp_path):
    returns_out = tmp_path / "returns.jsonl"
    weights_out = tmp_path / "weights.jsonl"
    returns_out.write_bytes(b"old returns\n")
    weights_out.write_bytes(b"old weights\n")
    returns_fixture = tmp_path / "new-returns.jsonl"
    weights_fixture = tmp_path / "new-weights.jsonl"
    returns_fixture.write_text('{"date":"2026-07-23","return":0.01}\n')
    weights_fixture.write_text('{"date":"2026-07-23","weights":{}}\n')
    script = _write_script(
        tmp_path / "stage.R",
        """
        args <- commandArgs(trailingOnly = TRUE)
        value_for <- function(flag) args[which(args == flag)[[1]] + 1]
        out <- value_for("--out")
        weights_out <- value_for("--weights-out")
        if (file.exists(out) || file.exists(weights_out)) stop("staging path already existed")
        if (out == value_for("--canonical-out")) stop("canonical returns path passed to child")
        if (weights_out == value_for("--canonical-weights")) stop("canonical weights path passed to child")
        if (dirname(out) != dirname(value_for("--canonical-out"))) stop("returns crossed filesystems")
        if (dirname(weights_out) != dirname(value_for("--canonical-weights"))) stop("weights crossed filesystems")
        if (!file.copy(value_for("--returns-fixture"), out)) stop("returns copy failed")
        if (!file.copy(value_for("--weights-fixture"), weights_out)) stop("weights copy failed")
        """,
    )

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(returns_out),
        weights_out=str(weights_out),
        extra_args=(
            "--canonical-out",
            str(returns_out),
            "--canonical-weights",
            str(weights_out),
            "--returns-fixture",
            str(returns_fixture),
            "--weights-fixture",
            str(weights_fixture),
        ),
    )

    assert result.ok is True
    assert result.n_returns == 1
    assert result.n_weights == 1
    assert result.returns_path == str(returns_out)
    assert result.weights_path == str(weights_out)
    assert returns_out.read_bytes() == returns_fixture.read_bytes()
    assert weights_out.read_bytes() == weights_fixture.read_bytes()


@_needs_r
def test_run_creates_fresh_nested_output_directories(tmp_path):
    returns_out = tmp_path / "new" / "returns" / "returns.jsonl"
    weights_out = tmp_path / "new" / "weights" / "weights.jsonl"
    returns_fixture = tmp_path / "returns-fixture.jsonl"
    weights_fixture = tmp_path / "weights-fixture.jsonl"
    returns_fixture.write_text('{"date":"2026-07-23","return":0.01}\n')
    weights_fixture.write_text('{"date":"2026-07-23","weights":{}}\n')
    script = _write_fixture_copy_script(tmp_path / "nested_outputs.R")

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(returns_out),
        weights_out=str(weights_out),
        extra_args=(
            "--returns-fixture",
            str(returns_fixture),
            "--weights-fixture",
            str(weights_fixture),
        ),
    )

    assert result.ok is True
    assert returns_out.read_bytes() == returns_fixture.read_bytes()
    assert weights_out.read_bytes() == weights_fixture.read_bytes()


@_needs_r
def test_returns_and_weights_path_aliases_are_rejected(tmp_path):
    alias_parent = tmp_path / "alias"
    alias_parent.mkdir()
    canonical = tmp_path / "same.jsonl"
    old_bytes = b'{"date":"2025-01-01","return":0.9}\n'
    canonical.write_bytes(old_bytes)
    script = _write_script(tmp_path / "must_not_run.R", 'stop("must not run")\n')

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(alias_parent / ".." / canonical.name),
        weights_out=str(canonical),
    )

    assert result.ok is False
    assert "different files" in (result.error or "")
    assert canonical.read_bytes() == old_bytes


@_needs_r
def test_publish_error_rolls_back_both_canonical_artifacts(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    returns_out = tmp_path / "returns.jsonl"
    weights_out = tmp_path / "weights.jsonl"
    old_returns = b'{"date":"2025-01-01","return":0.9}\n'
    old_weights = b'{"date":"2025-01-01","weights":{"OLD":1.0}}\n'
    returns_out.write_bytes(old_returns)
    weights_out.write_bytes(old_weights)
    returns_fixture = tmp_path / "new-returns.jsonl"
    weights_fixture = tmp_path / "new-weights.jsonl"
    returns_fixture.write_text('{"date":"2026-07-23","return":0.01}\n')
    weights_fixture.write_text('{"date":"2026-07-23","weights":{}}\n')
    script = _write_fixture_copy_script(tmp_path / "publish_error.R")
    real_replace = rr.os.replace
    failed_once = False

    def fail_weights_publish_once(src, dst):
        nonlocal failed_once
        if not failed_once and Path(dst) == weights_out:
            failed_once = True
            raise OSError("injected weights publish failure")
        real_replace(src, dst)

    monkeypatch.setattr(rr.os, "replace", fail_weights_publish_once)

    result = rr.run_r_strategy(
        script,
        "2026-07-23",
        str(returns_out),
        weights_out=str(weights_out),
        extra_args=(
            "--returns-fixture",
            str(returns_fixture),
            "--weights-fixture",
            str(weights_fixture),
        ),
    )

    assert result.ok is False
    assert "publish" in (result.error or "")
    assert returns_out.read_bytes() == old_returns
    assert weights_out.read_bytes() == old_weights


@_needs_r
def test_exit_zero_without_fresh_returns_preserves_canonical_artifact(tmp_path):
    out = tmp_path / "returns.jsonl"
    old_bytes = b'{"date":"2025-01-01","return":0.9}\n'
    out.write_bytes(old_bytes)
    script = _write_script(tmp_path / "no_write.R", "invisible(NULL)\n")

    result = run_r_strategy(script, "2026-07-23", str(out))

    assert result.ok is False
    assert "did not create" in (result.error or "")
    assert out.read_bytes() == old_bytes


@_needs_r
def test_requested_weights_must_be_fresh_and_preserve_canonical_artifacts(tmp_path):
    out = tmp_path / "returns.jsonl"
    weights_out = tmp_path / "weights.jsonl"
    old_returns = b'{"date":"2025-01-01","return":0.9}\n'
    old_weights = b'{"date":"2025-01-01","weights":{"OLD":1.0}}\n'
    out.write_bytes(old_returns)
    weights_out.write_bytes(old_weights)
    returns_fixture = tmp_path / "fresh.jsonl"
    returns_fixture.write_text('{"date":"2026-07-23","return":0.01}\n')
    script = _write_fixture_copy_script(tmp_path / "returns_only.R")

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(out),
        weights_out=str(weights_out),
        extra_args=("--returns-fixture", str(returns_fixture)),
    )

    assert result.ok is False
    assert "weights" in (result.error or "") and "did not create" in (result.error or "")
    assert out.read_bytes() == old_returns
    assert weights_out.read_bytes() == old_weights


@_needs_r
def test_fresh_empty_returns_is_valid_for_returns_only_invocation(tmp_path):
    out = tmp_path / "returns.jsonl"
    out.write_bytes(b"stale\n")
    fixture = tmp_path / "empty.jsonl"
    fixture.write_bytes(b"")
    script = _write_fixture_copy_script(tmp_path / "empty.R")

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(out),
        extra_args=("--returns-fixture", str(fixture)),
    )

    assert result.ok is True
    assert result.n_returns == 0
    assert result.weights_path is None
    assert out.read_bytes() == b""


@pytest.mark.parametrize(
    "payload",
    [
        '{"return":0.01}\n',
        '{"date":"2026-07-23"}\n',
        '{"date":"2026-02-30","return":0.01}\n',
        '{"date":"20260723","return":0.01}\n',
        '{"date":"2026-07-24","return":0.01}\n',
        '{"date":"2026-07-22","return":0.01}\n{"date":"2026-07-22","return":0.02}\n',
        '{"date":"2026-07-23","return":0.01}\n{"date":"2026-07-22","return":0.02}\n',
        '{"date":"2026-07-23","return":true}\n',
        '{"date":"2026-07-23","return":NaN}\n',
        '{"date":"2026-07-23","return":0.01,"return":0.02}\n',
        '{"date":"2026-07-23","return":' + "1" * 400 + "}\n",
    ],
    ids=[
        "missing-date",
        "missing-return",
        "invalid-date",
        "non-iso-date",
        "future-date",
        "duplicate-date",
        "descending-date",
        "boolean-return",
        "nonfinite-return",
        "duplicate-object-key",
        "overflowing-integer-return",
    ],
)
@_needs_r
def test_invalid_fresh_returns_fail_without_replacing_canonical(tmp_path, payload):
    out = tmp_path / "returns.jsonl"
    old_bytes = b'{"date":"2025-01-01","return":0.9}\n'
    out.write_bytes(old_bytes)
    fixture = tmp_path / "invalid.jsonl"
    fixture.write_text(payload)
    script = _write_fixture_copy_script(tmp_path / "invalid_returns.R")

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(out),
        extra_args=("--returns-fixture", str(fixture)),
    )

    assert result.ok is False
    assert "invalid returns" in (result.error or "")
    assert out.read_bytes() == old_bytes


@pytest.mark.parametrize(
    "payload",
    [
        '{"weights":{}}\n',
        '{"date":"2026-07-23"}\n',
        '{"date":"2026-02-30","weights":{}}\n',
        '{"date":"2026-07-24","weights":{}}\n',
        '{"date":"2026-07-22","weights":{}}\n{"date":"2026-07-22","weights":{}}\n',
        '{"date":"2026-07-23","weights":{}}\n{"date":"2026-07-22","weights":{}}\n',
        '{"date":"2026-07-23","weights":[]}\n',
        '{"date":"2026-07-23","weights":{"":0.5}}\n',
        '{"date":"2026-07-23","weights":{"AAA":true}}\n',
        '{"date":"2026-07-23","weights":{"AAA":NaN}}\n',
        '{"date":"2026-07-23","weights":{"AAA":0.5,"AAA":-0.5}}\n',
        '{"date":"2026-07-23","weights":{"AAA":' + "1" * 400 + "}}\n",
    ],
    ids=[
        "missing-date",
        "missing-weights",
        "invalid-date",
        "future-date",
        "duplicate-date",
        "descending-date",
        "weights-not-object",
        "empty-ticker",
        "boolean-weight",
        "nonfinite-weight",
        "duplicate-ticker",
        "overflowing-integer-weight",
    ],
)
@_needs_r
def test_invalid_requested_weights_fail_without_replacing_either_artifact(tmp_path, payload):
    out = tmp_path / "returns.jsonl"
    weights_out = tmp_path / "weights.jsonl"
    old_returns = b'{"date":"2025-01-01","return":0.9}\n'
    old_weights = b'{"date":"2025-01-01","weights":{"OLD":1.0}}\n'
    out.write_bytes(old_returns)
    weights_out.write_bytes(old_weights)
    returns_fixture = tmp_path / "valid-returns.jsonl"
    weights_fixture = tmp_path / "invalid-weights.jsonl"
    returns_fixture.write_text('{"date":"2026-07-23","return":0.01}\n')
    weights_fixture.write_text(payload)
    script = _write_fixture_copy_script(tmp_path / "invalid_weights.R")

    result = run_r_strategy(
        script,
        "2026-07-23",
        str(out),
        weights_out=str(weights_out),
        extra_args=(
            "--returns-fixture",
            str(returns_fixture),
            "--weights-fixture",
            str(weights_fixture),
        ),
    )

    assert result.ok is False
    assert "invalid weights" in (result.error or "")
    assert out.read_bytes() == old_returns
    assert weights_out.read_bytes() == old_weights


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


@pytest.mark.parametrize(
    ("cost_bps", "turnover"),
    [
        (-1.0, 0.25),
        (True, 0.25),
        (float("nan"), 0.25),
        (float("inf"), 0.25),
        (10000.1, 0.25),
        (0.0, -0.1),
        (0.0, True),
        (0.0, float("nan")),
        (0.0, float("inf")),
        (0.0, 100.1),
    ],
)
def test_legacy_cost_model_rejects_unsafe_rates_before_zero_cost_shortcut(
    cost_bps: object, turnover: object
) -> None:
    from sibyl.research.r_strategy_runner import apply_cost_model

    with pytest.raises(ValueError, match="cost_bps|assumed_daily_turnover"):
        apply_cost_model(
            [("d1", 0.01)],
            [],
            cost_bps=cost_bps,  # type: ignore[arg-type]
            assumed_daily_turnover=turnover,  # type: ignore[arg-type]
        )
