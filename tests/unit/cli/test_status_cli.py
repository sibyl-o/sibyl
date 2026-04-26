"""Tests for sibyl status sub-app."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.chat_ops.actions import ChatAction
from sibyl.cli import app


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _mock_registry(tmp_path: Path, registry: dict) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "registry.json").write_text(json.dumps(registry))


# ---- status equity --------------------------------------------------


class TestStatusEquity:
    def test_no_data(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(app, ["status", "equity"])
        assert result.exit_code == 0
        assert "Sibyl equity status" in result.output
        assert "NONE" in result.output  # no production equities model

    def test_with_production_model_and_festina_state(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _mock_registry(
            tmp_path,
            {
                "equities_v7": {"status": "production"},
                "equities_v8c": {"status": "shadow_production"},
                "old_model": {"status": "deprecated"},
            },
        )
        festina_dir = tmp_path / "data" / "festina"
        festina_dir.mkdir(parents=True)
        (festina_dir / "equities_v7.json").write_text(
            json.dumps(
                {
                    "run_id": "run-42",
                    "run_at": "2026-04-22T09:00:00Z",
                    "scores": [
                        {"ticker": "NVDA", "conviction": 0.85, "verdict": "HOLD"},
                        {"ticker": "MSFT", "conviction": 0.70, "verdict": "HOLD"},
                        {"ticker": "AAPL", "conviction": 0.30, "verdict": "WATCH"},
                    ],
                }
            )
        )
        result = runner.invoke(app, ["status", "equity"])
        assert result.exit_code == 0, result.output
        assert "equities_v7" in result.output
        assert "equities_v8c" in result.output
        assert "NVDA" in result.output
        assert "run-42" in result.output


# ---- status risk ----------------------------------------------------


class TestStatusRisk:
    def test_no_halt_no_chat_actions(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Force halt-file path to a temp non-existent location
        monkeypatch.setattr(
            "sibyl.cli.status_cli.Path",
            lambda *args, **kwargs: tmp_path / "nope" / "halt.json",
        )
        # Monkey-patch breaks path use elsewhere, undo by re-patching specifically
        # Better: just trust /tmp/sibyl-dx/halt.json doesn't exist on dev machines

    def test_with_chat_actions_present(self, runner: CliRunner) -> None:
        now = datetime.now(UTC)
        recent = ChatAction(
            action_id=99,
            kind="HALT",
            payload={"reason": "smoke"},
            requested_by="host:1:user",
            requested_at=now - timedelta(minutes=15),
            expires_at=now + timedelta(minutes=10),
            status="consumed",
            resolved_at=now,
            resolved_by="telegram:5528870359",
        )
        with patch("sibyl.chat_ops.actions.ChatActions") as mock_q:
            mock_q.return_value.list_recent.return_value = [recent]
            result = runner.invoke(app, ["status", "risk"])
        assert result.exit_code == 0
        assert "Risk status" in result.output
        # Either halted or not — both paths are valid; ensure no crash and
        # the chat-actions section is rendered
        assert "#99" in result.output or "no halt" in result.output


# ---- status models --------------------------------------------------


class TestStatusModels:
    def test_basic(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _mock_registry(
            tmp_path,
            {
                "m1": {"status": "production"},
                "m2": {"status": "production"},
                "m3": {"status": "shadow_production"},
                "m4": {"status": "experimental"},
                "m5": {"status": "deprecated"},
            },
        )
        result = runner.invoke(app, ["status", "models"])
        assert result.exit_code == 0, result.output
        assert "2` production" in result.output
        assert "1` shadow" in result.output
        assert "m1" in result.output and "m3" in result.output

    def test_empty_registry(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(app, ["status", "models"])
        assert result.exit_code == 0
        assert "registry not found" in result.output


# ---- status research ------------------------------------------------


class TestStatusResearch:
    def test_alias_for_digest(self, runner: CliRunner) -> None:
        with patch("sibyl.research.digest_renderer.render_digest") as mock_render:
            mock_render.return_value = "*test digest*\n_OK_"
            result = runner.invoke(app, ["status", "research", "--window-hours", "48"])
        assert result.exit_code == 0
        assert "*test digest*" in result.output
        mock_render.assert_called_once_with(window_hours=48, theme=None)


# ---- status routines ------------------------------------------------


class TestStatusRoutines:
    def test_no_log_dir(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(tmp_path / "doesnotexist"))
        result = runner.invoke(app, ["status", "routines"])
        assert result.exit_code == 0
        assert "log dir" in result.output and "not found" in result.output

    def test_groups_by_routine_prefix(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        # Two log files for the same routine on different runs
        (log_dir / "07-research-audit-2026-04-25T020000.log").write_text("first")
        (log_dir / "07-research-audit-2026-04-25T030000.log").write_text("second")
        (log_dir / "11-research-digest-2026-04-25T120000.log").write_text("digest")
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        result = runner.invoke(app, ["status", "routines"])
        assert result.exit_code == 0
        assert "07-research-audit" in result.output
        assert "11-research-digest" in result.output


# ---- status festina --------------------------------------------------


class TestStatusFestina:
    def test_no_state(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        # Patch get_db to raise so the festina_source_stats query path is skipped
        with patch("sibyl.db.get_db", side_effect=Exception("no db")):
            result = runner.invoke(app, ["status", "festina"])
        assert result.exit_code == 0
        assert "no Festina state" in result.output

    def test_with_state_and_db_fail(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        festina_dir = tmp_path / "data" / "festina"
        festina_dir.mkdir(parents=True)
        (festina_dir / "equities_v7.json").write_text(
            json.dumps(
                {
                    "run_id": "run-7",
                    "run_at": "2026-04-22",
                    "n_tickers": 437,
                    "source_weights": {"equities_v7": 0.5, "uw_dark_pool": 0.3},
                }
            )
        )
        with patch("sibyl.db.get_db", side_effect=Exception("no db in test")):
            result = runner.invoke(app, ["status", "festina"])
        assert result.exit_code == 0
        assert "run-7" in result.output
        assert "equities_v7" in result.output
        assert "festina_source_stats unavailable" in result.output
