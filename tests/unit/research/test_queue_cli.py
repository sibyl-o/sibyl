"""Tests for `sibyl research queue ...` CLI commands.

Exercises typer wiring + the impl helpers in research_cli.py.
ResearchQueue is mocked so no DB connection is required.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.cli import app
from sibyl.research.queue import Ticket


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _stub_ticket(
    ticket_id: int = 7,
    kind: str = "AUDIT",
    payload: dict | None = None,
    status: str = "claimed",
) -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        kind=kind,
        payload=payload or {"path": "src/sibyl/risk/"},
        status=status,
        priority=5,
        retry_count=0,
        created_at=datetime.now(UTC),
        claimed_at=datetime.now(UTC) if status != "queued" else None,
        claimed_by="test:1234:ROUTINE" if status != "queued" else None,
    )


# ---- enqueue ---------------------------------------------------------


class TestEnqueueCommand:
    def test_basic_enqueue(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.enqueue.return_value = 42
            result = runner.invoke(
                app,
                [
                    "research",
                    "queue",
                    "enqueue",
                    "AUDIT",
                    '{"path": "src/sibyl/risk/"}',
                    "--priority",
                    "7",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "42" in result.output
        mock_q.return_value.enqueue.assert_called_once_with(
            "AUDIT", {"path": "src/sibyl/risk/"}, priority=7
        )

    def test_invalid_kind_exits_2(self, runner: CliRunner) -> None:
        result = runner.invoke(
            app,
            ["research", "queue", "enqueue", "BOGUS", "{}"],
        )
        assert result.exit_code == 2

    def test_malformed_json_exits_2(self, runner: CliRunner) -> None:
        result = runner.invoke(
            app,
            ["research", "queue", "enqueue", "AUDIT", "not-json"],
        )
        assert result.exit_code == 2

    def test_array_payload_rejected(self, runner: CliRunner) -> None:
        result = runner.invoke(
            app,
            ["research", "queue", "enqueue", "AUDIT", "[1,2,3]"],
        )
        assert result.exit_code == 2


# ---- claim -----------------------------------------------------------


class TestClaimCommand:
    def test_claim_returns_json_on_stdout(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.claim_next.return_value = _stub_ticket()
            result = runner.invoke(app, ["research", "queue", "claim", "--kind", "AUDIT"])
        assert result.exit_code == 0, result.output
        # First non-status line should be parseable JSON
        json_line = next(
            line for line in result.output.splitlines() if line.strip().startswith("{")
        )
        parsed = json.loads(json_line)
        assert parsed["ticket_id"] == 7
        assert parsed["kind"] == "AUDIT"

    def test_claim_empty_exits_99(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.claim_next.return_value = None
            result = runner.invoke(app, ["research", "queue", "claim", "--kind", "AUDIT"])
        assert result.exit_code == 99
        # JSON output mode emits an "empty" sentinel
        json_line = next(
            (line for line in result.output.splitlines() if line.strip().startswith("{")),
            None,
        )
        assert json_line is not None
        assert json.loads(json_line)["empty"] is True

    def test_claim_invalid_kind_exits_2(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["research", "queue", "claim", "--kind", "BOGUS"])
        assert result.exit_code == 2

    def test_claim_no_kind_uses_all(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.claim_next.return_value = None
            result = runner.invoke(app, ["research", "queue", "claim"])
        assert result.exit_code == 99
        # Verify all valid kinds passed through
        call_kwargs = mock_q.return_value.claim_next.call_args.kwargs
        kinds = call_kwargs["kinds"]
        assert "AUDIT" in kinds and "HYPOTHESIS" in kinds


# ---- complete --------------------------------------------------------


class TestCompleteCommand:
    def test_complete_basic(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            result = runner.invoke(
                app,
                [
                    "research",
                    "queue",
                    "complete",
                    "7",
                    "--outcome",
                    '{"status": "PASS"}',
                    "--evidence",
                    "data/research/7.json",
                ],
            )
        assert result.exit_code == 0, result.output
        mock_q.return_value.complete.assert_called_once_with(
            7, {"status": "PASS"}, evidence_uri="data/research/7.json"
        )

    def test_complete_invalid_outcome_json(self, runner: CliRunner) -> None:
        result = runner.invoke(
            app,
            [
                "research",
                "queue",
                "complete",
                "7",
                "--outcome",
                "not-json",
            ],
        )
        assert result.exit_code == 2


# ---- fail ------------------------------------------------------------


class TestFailCommand:
    def test_fail_terminal(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            result = runner.invoke(
                app,
                ["research", "queue", "fail", "11", "--error", "claude exited 1"],
            )
        assert result.exit_code == 0
        mock_q.return_value.fail.assert_called_once_with(11, "claude exited 1", retry=False)

    def test_fail_with_retry(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            result = runner.invoke(
                app,
                ["research", "queue", "fail", "11", "--error", "transient", "--retry"],
            )
        assert result.exit_code == 0
        mock_q.return_value.fail.assert_called_once_with(11, "transient", retry=True)


# ---- list & stats ----------------------------------------------------


class TestListCommand:
    def test_list_renders_table(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.list_tickets.return_value = [
                _stub_ticket(ticket_id=i) for i in (1, 2, 3)
            ]
            result = runner.invoke(
                app, ["research", "queue", "list", "--kind", "AUDIT", "--limit", "10"]
            )
        assert result.exit_code == 0, result.output
        assert "Research Queue" in result.output

    def test_list_empty_message(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.list_tickets.return_value = []
            result = runner.invoke(app, ["research", "queue", "list"])
        assert result.exit_code == 0
        assert "no tickets" in result.output

    def test_list_json_output(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.list_tickets.return_value = [_stub_ticket()]
            result = runner.invoke(app, ["research", "queue", "list", "--json"])
        assert result.exit_code == 0
        # Last lines are JSON array
        json_line = next(line for line in result.output.splitlines() if line.startswith("["))
        rows = json.loads(json_line)
        assert rows[0]["ticket_id"] == 7


class TestStatsCommand:
    def test_stats_table(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.stats.return_value = {
                "AUDIT": {"completed": 8, "queued": 2},
                "HYPOTHESIS": {"completed": 3},
            }
            result = runner.invoke(app, ["research", "queue", "stats"])
        assert result.exit_code == 0, result.output
        assert "AUDIT" in result.output
        assert "HYPOTHESIS" in result.output

    def test_stats_empty_message(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.stats.return_value = {}
            result = runner.invoke(app, ["research", "queue", "stats", "--window-hours", "24"])
        assert result.exit_code == 0
        assert "no tickets" in result.output


# ---- cancel ----------------------------------------------------------


class TestCancelCommand:
    def test_cancel(self, runner: CliRunner) -> None:
        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            result = runner.invoke(app, ["research", "queue", "cancel", "13"])
        assert result.exit_code == 0
        mock_q.return_value.cancel.assert_called_once_with(13)
