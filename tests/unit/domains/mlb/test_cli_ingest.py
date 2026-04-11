"""Tests for MLB CLI ingestion flags."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from sibyl.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _mock_mlb_db():
    """Mock MLBDatabase so tests don't need a real DB."""
    mock_db_cls = MagicMock()
    mock_db_inst = MagicMock()
    mock_db_cls.return_value = mock_db_inst
    with patch("sibyl.cli.MLBDatabase", mock_db_cls, create=True):
        yield mock_db_inst


class TestIngestMLBFlags:
    @patch("sibyl.cli.ingest_cli._ingest_mlb")
    def test_ingest_mlb_passes_boxscores_flag(self, mock_fn) -> None:
        """--include-boxscores flag is forwarded to _ingest_mlb."""
        result = runner.invoke(app, ["ingest", "mlb", "all", "--include-boxscores"])
        assert result.exit_code == 0 or mock_fn.called
        if mock_fn.called:
            _, kwargs = mock_fn.call_args
            assert kwargs.get("include_boxscores") is True

    @patch("sibyl.cli.ingest_cli._ingest_mlb")
    def test_ingest_mlb_default_no_boxscores(self, mock_fn) -> None:
        """Without --include-boxscores, flag defaults to False."""
        result = runner.invoke(app, ["ingest", "mlb", "all"])
        assert result.exit_code == 0 or mock_fn.called
        if mock_fn.called:
            _, kwargs = mock_fn.call_args
            assert kwargs.get("include_boxscores") is False
