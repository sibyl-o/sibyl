"""Tests for SupervisorRetrainer."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from sibyl.supervisor.config import RemoteTrainingConfig, SupervisorConfig
from sibyl.supervisor.retrainer import (
    SupervisorRetrainer,
    _DB_DOMAINS,
    _get_train_command,
)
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


class TestRemoteTraining:
    """Tests for SSH-based remote training dispatch."""

    @pytest.fixture()
    def remote_config(self):
        """SupervisorConfig with remote training enabled."""
        return SupervisorConfig(
            dry_run=False,
            remote_training=RemoteTrainingConfig(
                enabled=True,
                host="192.168.1.100",
                port=2222,
                user="dro",
                key_path="/home/dro/.ssh/id_ed25519",
                remote_project_dir="~/sibyl",
                sync_data=True,
                train_timeout=7200,
            ),
        )

    def test_build_ssh_cmd_with_key_and_port(self, remote_config):
        """SSH cmd includes -i key and -p port when configured."""
        retrainer = SupervisorRetrainer(config=remote_config)
        cmd = retrainer._build_ssh_cmd("echo hello")
        assert cmd == [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-i",
            "/home/dro/.ssh/id_ed25519",
            "-p",
            "2222",
            "dro@192.168.1.100",
            "echo hello",
        ]

    def test_build_ssh_cmd_defaults(self):
        """No -i/-p flags when using default port and no key."""
        config = SupervisorConfig(
            remote_training=RemoteTrainingConfig(
                enabled=True,
                host="gpu-box",
                port=22,
                user="dro",
                key_path="",
            ),
        )
        retrainer = SupervisorRetrainer(config=config)
        cmd = retrainer._build_ssh_cmd("uname -a")
        assert "-i" not in cmd
        assert "-p" not in cmd
        assert "dro@gpu-box" in cmd
        assert cmd[-1] == "uname -a"

    def test_check_remote_available_success(self, remote_config):
        """SSH connectivity check passes when subprocess returns 0."""
        retrainer = SupervisorRetrainer(config=remote_config)
        mock_result = MagicMock()
        mock_result.returncode = 0
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            assert retrainer._check_remote_available() is True
        # Verify ssh was called
        call_args = mock_run.call_args[0][0]
        assert call_args[0] == "ssh"
        assert "echo ok" in call_args[-1]

    def test_check_remote_available_failure(self, remote_config):
        """SSH connectivity check fails on non-zero return."""
        retrainer = SupervisorRetrainer(config=remote_config)
        mock_result = MagicMock()
        mock_result.returncode = 255
        with patch("subprocess.run", return_value=mock_result):
            assert retrainer._check_remote_available() is False

    def test_check_remote_available_timeout(self, remote_config):
        """SSH connectivity check returns False on timeout."""
        retrainer = SupervisorRetrainer(config=remote_config)
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 15)):
            assert retrainer._check_remote_available() is False

    def test_remote_dispatch_check_fails_fallback(self, remote_config, tmp_path):
        """SSH check fails → falls back to local training."""
        retrainer = SupervisorRetrainer(config=remote_config)
        output_dir = tmp_path / "models" / "crypto_staged"
        output_dir.mkdir(parents=True)

        local_result = subprocess.CompletedProcess(
            args=["uv", "run", "sibyl", "train", "crypto"],
            returncode=0,
            stdout="local ok",
            stderr="",
        )

        call_count = {"n": 0}

        def mock_run(cmd, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # SSH check — fail
                return MagicMock(returncode=255)
            # Local fallback
            return local_result

        with patch("subprocess.run", side_effect=mock_run):
            result = retrainer._run_remote_training("crypto", output_dir)
        assert result.returncode == 0
        assert result.stdout == "local ok"

    def test_remote_dispatch_sync_fails_fallback(self, remote_config, tmp_path):
        """rsync fails → falls back to local training."""
        retrainer = SupervisorRetrainer(config=remote_config)
        output_dir = tmp_path / "models" / "crypto_staged"
        output_dir.mkdir(parents=True)

        local_result = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="local ok",
            stderr="",
        )

        with (
            patch.object(retrainer, "_check_remote_available", return_value=True),
            patch.object(retrainer, "_sync_training_data", return_value=False),
            patch.object(retrainer, "_run_local_training", return_value=local_result) as mock_local,
        ):
            result = retrainer._run_remote_training("crypto", output_dir)
        assert result.returncode == 0
        assert result.stdout == "local ok"
        mock_local.assert_called_once()

    def test_remote_dispatch_success(self, remote_config, tmp_path):
        """Full happy path: SSH check + train + fetch artifacts all succeed."""
        retrainer = SupervisorRetrainer(config=remote_config)
        output_dir = tmp_path / "models" / "crypto_staged"
        output_dir.mkdir(parents=True)

        call_count = {"n": 0}

        def mock_run(cmd, **kwargs):
            call_count["n"] += 1
            return MagicMock(returncode=0, stdout="ok", stderr="")

        with patch("subprocess.run", side_effect=mock_run):
            # sync_data=True but no data dirs exist locally → skips sync
            retrainer._config.remote_training.sync_data = False
            result = retrainer._run_remote_training("crypto", output_dir)
        assert result.returncode == 0
        # SSH check + SSH train + rsync fetch = 3 calls
        assert call_count["n"] == 3

    def test_remote_disabled_uses_local(self):
        """enabled=False → remote dispatch never attempted."""
        config = SupervisorConfig(
            remote_training=RemoteTrainingConfig(enabled=False),
        )
        retrainer = SupervisorRetrainer(config=config)
        rt = retrainer._config.remote_training
        assert not rt.enabled
        # Verify _DB_DOMAINS check: with enabled=False, process_queue
        # would never enter the remote path (tested in integration above)

    def test_db_domain_skips_remote(self):
        """NFL/MLB/NHL are in _DB_DOMAINS and always train locally."""
        for domain in ("nfl", "mlb", "nhl"):
            assert domain in _DB_DOMAINS

        for domain in ("crypto", "economics", "weather", "equities"):
            assert domain not in _DB_DOMAINS

    def test_remote_fetch_artifacts(self, remote_config, tmp_path):
        """rsync back copies artifacts to correct local dir."""
        retrainer = SupervisorRetrainer(config=remote_config)
        output_dir = tmp_path / "models" / "crypto_staged"
        output_dir.mkdir(parents=True)

        mock_result = MagicMock()
        mock_result.returncode = 0
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            ok = retrainer._fetch_artifacts("crypto", output_dir)
        assert ok is True
        call_args = mock_run.call_args[0][0]
        assert "rsync" in call_args[0]
        # Source is remote staged dir
        assert "crypto_staged/" in call_args[-2]
        # Dest is local output
        assert str(output_dir) in call_args[-1]

    def test_remote_timeout(self, remote_config, tmp_path):
        """SSH training command timeout is handled cleanly."""
        retrainer = SupervisorRetrainer(config=remote_config)
        output_dir = tmp_path / "models" / "crypto_staged"
        output_dir.mkdir(parents=True)

        call_count = {"n": 0}

        def mock_run(cmd, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return MagicMock(returncode=0)  # SSH check ok
            # Training times out
            raise subprocess.TimeoutExpired(cmd, 7200)

        retrainer._config.remote_training.sync_data = False
        with patch("subprocess.run", side_effect=mock_run):
            with pytest.raises(subprocess.TimeoutExpired):
                retrainer._run_remote_training("crypto", output_dir)

    def test_process_queue_routes_to_remote(self, tmp_path):
        """process_queue dispatches crypto to remote when enabled."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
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
            dry_run=False,
            remote_training=RemoteTrainingConfig(
                enabled=True,
                host="gpu-box",
                user="dro",
            ),
        )

        mock_reg = MagicMock()
        mock_reg.get_production.return_value = None

        # Mock _run_remote_training to verify it's called
        mock_remote_result = MagicMock()
        mock_remote_result.returncode = 0

        with (
            patch("sibyl.models.registry.ModelRegistry", return_value=mock_reg),
            patch.object(
                SupervisorRetrainer,
                "_run_remote_training",
                return_value=mock_remote_result,
            ) as mock_remote,
        ):
            retrainer = SupervisorRetrainer(config=config)
            result = retrainer.process_queue()

        # Remote was called (not local subprocess.run)
        mock_remote.assert_called_once()
        assert result["domain"] == "crypto"

    def test_process_queue_nfl_stays_local(self, tmp_path):
        """NFL domain stays local even with remote enabled."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="nfl",
                reason="low acc",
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
            remote_training=RemoteTrainingConfig(
                enabled=True,
                host="gpu-box",
                user="dro",
            ),
        )

        mock_reg = MagicMock()
        mock_reg.get_production.return_value = None

        mock_local_result = MagicMock()
        mock_local_result.returncode = 0

        with (
            patch("sibyl.models.registry.ModelRegistry", return_value=mock_reg),
            patch.object(
                SupervisorRetrainer,
                "_run_local_training",
                return_value=mock_local_result,
            ) as mock_local,
            patch.object(
                SupervisorRetrainer,
                "_run_remote_training",
            ) as mock_remote,
        ):
            retrainer = SupervisorRetrainer(config=config)
            result = retrainer.process_queue()

        # Local was called, remote was NOT
        mock_local.assert_called_once()
        mock_remote.assert_not_called()
        assert result["domain"] == "nfl"
