"""CLI wiring for `sibyl monitor var-backtest` (file-input path)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from sibyl.cli import app as root_app


def _invoke(args: list[str]):
    return CliRunner().invoke(root_app, ["monitor", "var-backtest", *args])


def test_returns_file_runs_and_reports(tmp_path: Path):
    # 60 tiny-positive then 60 loss days → clustered breaches → MISCALIBRATED.
    returns = [0.001] * 60 + [-0.01] * 60
    f = tmp_path / "returns.txt"
    f.write_text("\n".join(str(r) for r in returns))
    result = _invoke(["--returns-file", str(f), "--window", "60", "--min-forecasts", "30"])
    assert result.exit_code == 0, result.output
    assert "var_backtest=" in result.output
    assert "MISCALIBRATED" in result.output


def test_too_few_returns_exits_one(tmp_path: Path):
    f = tmp_path / "few.txt"
    f.write_text("\n".join(["0.01"] * 10))
    result = _invoke(["--returns-file", str(f), "--window", "60"])
    assert result.exit_code == 1
    assert "cannot backtest" in result.output.lower()


def test_no_source_exits_two():
    result = _invoke(["--window", "60"])
    assert result.exit_code == 2

    assert "returns-file" in result.output or "from-pnl-history" in result.output
