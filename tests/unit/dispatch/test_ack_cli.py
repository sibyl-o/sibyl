"""``sibyl dispatch ack <id>`` — the re-acknowledgement CLI, driven through
Typer's runner (the queue is mocked; ``DispatchQueue.ack`` itself is covered
in ``test_pilot_filter.py``)."""

from __future__ import annotations

from unittest.mock import patch

from typer.testing import CliRunner


class TestAckCli:
    def test_ack_ok(self) -> None:
        from sibyl.cli import app

        with patch("sibyl.dispatch.queue.DispatchQueue") as mock_q:
            mock_q.return_value.ack.return_value = True
            result = CliRunner().invoke(app, ["dispatch", "ack", "7"])
        assert result.exit_code == 0, result.output
        mock_q.return_value.ack.assert_called_once_with(7)
        assert "acked dispatch 7" in result.output

    def test_ack_missing_row_exits_1(self) -> None:
        from sibyl.cli import app

        with patch("sibyl.dispatch.queue.DispatchQueue") as mock_q:
            mock_q.return_value.ack.return_value = False
            result = CliRunner().invoke(app, ["dispatch", "ack", "404"])
        assert result.exit_code == 1
        assert "no non-terminal dispatch 404" in result.output
