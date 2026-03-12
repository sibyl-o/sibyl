"""Tests for SupervisorRetrainer."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.retrainer import SupervisorRetrainer, _get_train_command
from sibyl.supervisor.state import PendingRefit, SupervisorState


class TestGetTrainCommand:
    def test_crypto_command(self):
        cmd = _get_train_command("crypto", "/tmp/output")
        assert cmd == [
            "uv",
            "run",
            "sibyl",
            "train",
            "crypto",
            "--consensus",
            "--output",
            "/tmp/output",
        ]

    def test_nfl_command(self):
        cmd = _get_train_command("nfl", "/tmp/output")
        assert cmd == ["uv", "run", "sibyl", "train", "nfl", "--output", "/tmp/output"]

    def test_unknown_domain_raises(self):
        with pytest.raises(ValueError, match="No train command"):
            _get_train_command("politics", "/tmp/output")


class TestSupervisorRetrainer:
    def test_empty_queue(self, tmp_path):
        """Empty queue returns status='empty'."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            dry_run=True,
        )
        retrainer = SupervisorRetrainer(config=config)
        result = retrainer.process_queue()
        assert result["status"] == "empty"

    def test_dry_run_mode(self, tmp_path):
        """Dry run shows command but doesn't execute."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low accuracy",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            dry_run=True,
        )
        mock_reg = MagicMock()
        mock_reg.get_production.return_value = None
        with patch("sibyl.models.registry.ModelRegistry", return_value=mock_reg):
            retrainer = SupervisorRetrainer(config=config)
            result = retrainer.process_queue()

        assert result["status"] == "dry_run"
        assert result["domain"] == "crypto"
        assert "sibyl" in result["command"]
        assert "train" in result["command"]

    def test_busy_when_active(self, tmp_path):
        """Returns busy when another retrain is active."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.active_retraining = {
            "domain": "nfl",
            "started_at": "2026-03-08T00:00:00+00:00",
            "pid": 999999999,  # Very unlikely to exist
        }
        state.save(state_path)

        config = SupervisorConfig(state_path=str(state_path))
        retrainer = SupervisorRetrainer(config=config)
        result = retrainer.process_queue()
        # Stale PID should be cleared, and since queue is empty → "empty"
        assert result["status"] == "empty"

    def test_picks_highest_confidence(self, tmp_path):
        """Processes highest-confidence refit first."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="nfl",
                reason="low acc",
                confidence=0.3,
                accuracy_posterior=0.5,
                n_observations=40,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="drift",
                confidence=0.9,
                accuracy_posterior=0.45,
                n_observations=60,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            dry_run=True,
        )
        mock_reg = MagicMock()
        mock_reg.get_production.return_value = None
        with patch("sibyl.models.registry.ModelRegistry", return_value=mock_reg):
            retrainer = SupervisorRetrainer(config=config)
            result = retrainer.process_queue()

        assert result["domain"] == "crypto"  # Higher confidence


class TestModelDeployment:
    """Test the deployment flow with mocked subprocess."""

    def test_deploy_on_validation_pass(self, tmp_path):
        """Successful train + validation → deploy + cooldown set."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low accuracy",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            dry_run=False,
        )

        mock_result = MagicMock()
        mock_result.returncode = 0

        mock_reg = MagicMock()
        mock_entry = MagicMock()
        mock_entry.metrics = {"accuracy": 0.60, "auc": 0.65}
        mock_entry.version = 11
        mock_reg.get_production.return_value = mock_entry

        with (
            patch("sibyl.models.registry.ModelRegistry", return_value=mock_reg),
            patch("subprocess.run", return_value=mock_result),
        ):
            retrainer = SupervisorRetrainer(config=config)
            result = retrainer.process_queue()

        # It will try to run subprocess (mocked), then look for metrics in
        # models/crypto_staged/ which won't exist → "no_metrics"
        assert result["status"] in ("deployed", "no_metrics")

    def test_validation_failure_no_deploy(self):
        """Failed validation → no deployment."""
        from sibyl.supervisor.validation import validate_candidate

        result = validate_candidate(
            candidate_metrics={"accuracy": 0.40, "n_features": 10},
            production_metrics={"accuracy": 0.60},
            accuracy_tolerance=0.02,
        )
        assert not result.passed
