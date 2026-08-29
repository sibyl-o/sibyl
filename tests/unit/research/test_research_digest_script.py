"""Tests for scripts.research_digest renderer + sibyl research promote CLI."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from sibyl.cli import app
from sibyl.research.tournament import (
    ChallengerSpec,
    EquityTournament,
    RoundResult,
)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


# ---- digest renderer -------------------------------------------------


class TestDigestRenderer:
    def test_empty_state_yields_no_activity(self) -> None:
        from sibyl.research.digest_renderer import render_digest

        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.stats.return_value = {}
            mock_q.return_value.recent_outcomes.return_value = []
            md = render_digest(window_hours=24)
        assert "Sibyl research digest" in md
        assert "no queue activity" in md

    def test_with_audit_findings(self) -> None:
        from datetime import UTC, datetime

        from sibyl.research.digest_renderer import render_digest
        from sibyl.research.queue import Ticket

        fake = Ticket(
            ticket_id=42,
            kind="AUDIT",
            payload={"path": "src/sibyl/risk/"},
            status="completed",
            priority=5,
            retry_count=0,
            created_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            outcome={
                "findings": [
                    {
                        "severity": "HIGH",
                        "risk_class": "lookahead",
                        "file": "src/sibyl/risk/foo.py",
                        "line": 42,
                        "description": "potential future-data read in calc_risk",
                    },
                    {
                        "severity": "LOW",
                        "risk_class": "nan",
                        "file": "src/sibyl/risk/bar.py",
                        "description": "missing NaN guard",
                    },
                ],
                "pr_url": "https://github.com/sibyl-o/sibyl/pull/123",
            },
        )

        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.stats.return_value = {"AUDIT": {"completed": 1}}
            mock_q.return_value.recent_outcomes.return_value = [fake]
            md = render_digest(window_hours=24)

        assert "AUDIT" in md
        assert "HIGH" in md
        assert "lookahead" in md
        assert "src/sibyl/risk/foo.py:42" in md
        assert "1 auto-PR(s)" in md

    def test_with_leaderboard_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from sibyl.research.digest_renderer import render_digest

        leaderboard_dir = tmp_path / "data" / "research"
        leaderboard_dir.mkdir(parents=True)
        leaderboard_file = leaderboard_dir / "tournament_leaderboard.json"
        leaderboard_file.write_text(
            json.dumps(
                [
                    {
                        "challenger_name": "ch1",
                        "mean_ic": 0.155,
                        "deflated_sharpe": 0.85,
                        "consecutive_lead_rounds": 4,
                        "eligible_for_shadow_soak": True,
                    },
                    {
                        "challenger_name": "ch2",
                        "mean_ic": 0.140,
                        "deflated_sharpe": 0.40,
                        "consecutive_lead_rounds": 1,
                        "eligible_for_shadow_soak": False,
                    },
                ]
            )
        )
        monkeypatch.chdir(tmp_path)

        with patch("sibyl.research.queue.ResearchQueue") as mock_q:
            mock_q.return_value.stats.return_value = {}
            mock_q.return_value.recent_outcomes.return_value = []
            md = render_digest(window_hours=24)

        assert "Tournament leaderboard" in md
        assert "ch1" in md
        assert "ch2" in md
        assert "IC=0.1550" in md


# ---- promote CLI -----------------------------------------------------


def _setup_tournament(tmp_path: Path, name: str, ics: list[float]) -> EquityTournament:
    state_path = tmp_path / "tournament_state.json"
    t = EquityTournament(
        state_path=state_path,
        baseline_ic=0.10,
        promotion_ic_delta=0.02,
        promotion_streak_required=2,
    )
    t.register_challenger(ChallengerSpec(name=name))
    for i, ic in enumerate(ics):
        t.record_round(
            RoundResult(
                challenger_name=name,
                round_at=f"2026-01-{1 + 7 * i:02d}",  # weekly (#2006)
                ic=ic,
                n_observations=400,
                n_tickers=400,
            )
        )
    return t


class TestPromoteCommand:
    def test_gate1_fails_when_model_missing(self, runner: CliRunner) -> None:
        with patch("sibyl.models.registry.ModelRegistry") as mock_reg:
            mock_reg.return_value._entries = {}
            mock_reg.return_value.get = MagicMock(return_value=None)
            result = runner.invoke(
                app,
                ["research", "promote", "ghost-model", "--to", "shadow_production"],
            )
        assert result.exit_code == 3
        assert "Gate 1 FAIL" in result.output

    def test_invalid_target_status_exits_2(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["research", "promote", "anything", "--to", "bogus_status"])
        assert result.exit_code == 2
        assert "invalid target status" in result.output

    def test_force_bypass_promotes_without_gates(self, runner: CliRunner) -> None:
        mock_entry = MagicMock(status="experimental")
        with patch("sibyl.models.registry.ModelRegistry") as mock_reg:
            mock_reg.return_value._entries = {"any-model": mock_entry}
            mock_reg.return_value.get = MagicMock(return_value=mock_entry)
            result = runner.invoke(
                app,
                [
                    "research",
                    "promote",
                    "any-model",
                    "--to",
                    "shadow_production",
                    "--force",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "promoted" in result.output
        mock_reg.return_value.promote.assert_called_once_with(
            "any-model", to_status="shadow_production"
        )

    def test_promote_succeeds_requests_chat_action_when_gates_pass(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Gate-success no longer calls registry.promote directly — it writes
        a PROMOTE chat-action and waits for Telegram confirm. The consumer
        applies the registry change once confirmed."""
        t = _setup_tournament(tmp_path, "winner", [0.20, 0.21, 0.19])
        mock_entry = MagicMock(status="experimental")
        with (
            patch("sibyl.models.registry.ModelRegistry") as mock_reg,
            patch("sibyl.research.tournament.EquityTournament", return_value=t),
            patch("sibyl.chat_ops.actions.ChatActions") as mock_ca,
        ):
            mock_reg.return_value._entries = {"winner": mock_entry}
            mock_reg.return_value.get = MagicMock(return_value=mock_entry)
            mock_ca.return_value.request.return_value = 12345
            result = runner.invoke(
                app,
                ["research", "promote", "winner", "--to", "shadow_production"],
            )
        assert result.exit_code == 0, result.output
        assert "Gate 1 PASS" in result.output
        assert "Gate 2 PASS" in result.output
        assert "Gate 3 PASS" in result.output
        assert "Gate 4 PASS" in result.output
        assert "All 4 gates passed" in result.output
        assert "Telegram approval requested" in result.output
        # registry.promote must NOT be called from gate-success path now;
        # it's the consumer's job after the operator confirms via Telegram.
        mock_reg.return_value.promote.assert_not_called()
        mock_ca.return_value.request.assert_called_once()

    def test_promote_denied_when_not_in_leaderboard(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        # Tournament has a different challenger; the promoted model_id isn't in board
        t = _setup_tournament(tmp_path, "other-model", [0.20, 0.21])
        mock_entry = MagicMock(status="experimental")
        with (
            patch("sibyl.models.registry.ModelRegistry") as mock_reg,
            patch("sibyl.research.tournament.EquityTournament", return_value=t),
        ):
            mock_reg.return_value._entries = {"unknown-challenger": mock_entry}
            mock_reg.return_value.get = MagicMock(return_value=mock_entry)
            result = runner.invoke(
                app,
                [
                    "research",
                    "promote",
                    "unknown-challenger",
                    "--to",
                    "shadow_production",
                ],
            )
        assert result.exit_code == 4
        assert "Gate 2 FAIL" in result.output
        assert "not in tournament leaderboard" in result.output
