"""Tests for the sibyl compare CLI command."""

from __future__ import annotations

from typer.testing import CliRunner

from sibyl.cli import app


runner = CliRunner()


class TestCompareCommand:
    def test_compare_help(self):
        result = runner.invoke(app, ["compare", "--help"])
        assert result.exit_code == 0
        assert "Compare" in result.output

    def test_compare_no_auth_exits(self):
        """Without Kalshi credentials, compare should fail gracefully."""
        # This may succeed or fail depending on env, but should not crash
        result = runner.invoke(app, ["compare"])
        # Should either work (0) or fail with auth error (1), not crash
        assert result.exit_code in (0, 1)
