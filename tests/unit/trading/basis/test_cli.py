"""tests/unit/trading/basis/test_cli.py — CliRunner smoke tests for basis-harvest CLI.

Two checks:
  (a) ``sibyl basis-harvest --help`` exits 0 and mentions "paper sleeve".
  (b) invoking with a monkeypatched ``run_once_sync`` returning a canned report
      exits 0 and echoes the dict.
"""

from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture()
def runner():
    from typer.testing import CliRunner as TCliRunner

    return TCliRunner()


@pytest.fixture()
def app():
    from sibyl.cli import app as sibyl_app

    return sibyl_app


class TestBasisHarvestCli:
    def test_help_exits_0_and_mentions_paper_sleeve(self, runner, app):
        result = runner.invoke(app, ["basis-harvest", "--help"])
        assert result.exit_code == 0, result.output
        # The docstring in the command mentions the paper sleeve
        assert "paper" in result.output.lower()

    def test_run_once_sync_monkeypatched_exits_0_and_echoes_report(self, runner, app, monkeypatch):
        canned: dict[str, Any] = {
            "quotes_fetched": 2,
            "orders_planned": 1,
            "fills_applied": 1,
            "actions": ["ENTER"],
            "skipped_reason": None,
            "halted": False,
            "mtm_point_written": True,
            "series_point_written": True,
        }

        import sibyl.trading.basis.orchestrator as _mod

        monkeypatch.setattr(_mod, "run_once_sync", lambda **kw: canned)

        result = runner.invoke(app, ["basis-harvest"])
        assert result.exit_code == 0, result.output
        # typer.echo(dict) renders as str(dict); check key presence
        assert "quotes_fetched" in result.output
        assert "fills_applied" in result.output

    def test_deadman_tripped_exits_2(self, runner, app, monkeypatch):
        """Exit-2 contract (house convention: 2 = detected, 1 = broken): the
        skip-streak dead-man exits 2 AFTER completing the cycle — the report is
        still echoed before the non-zero exit."""
        canned: dict[str, Any] = {
            "quotes_fetched": 0,
            "orders_planned": 0,
            "fills_applied": 0,
            "actions": [],
            "skipped_reason": "quote_fetch_error: boom",
            "halted": False,
            "mtm_point_written": False,
            "series_point_written": False,
            "error_skip_streak": 3,
            "deadman_tripped": True,
        }

        import sibyl.trading.basis.orchestrator as _mod

        monkeypatch.setattr(_mod, "run_once_sync", lambda **kw: canned)

        result = runner.invoke(app, ["basis-harvest"])
        assert result.exit_code == 2, result.output
        assert "error_skip_streak" in result.output  # cycle completed + echoed first
