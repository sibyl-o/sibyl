"""Supervisor retrainer — subprocess train → validate → deploy.

Processes the pending refit queue from SupervisorState:
  1. Pop highest-confidence PendingRefit
  2. Set active_retraining in state
  3. Run subprocess: uv run sibyl train {domain} ...
  4. Load candidate metrics from training output
  5. Validate via ModelValidator
  6. If passes: ModelRegistry.register() → promote() → update config
  7. If fails: log reason, move to refit_history, do NOT deploy
  8. Set domain cooldown
  9. Record Intervention with pre-metrics

Safety: Nice=10, one retrain at a time, dry-run default.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import signal
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.state import Intervention, locked_state
from sibyl.supervisor.validation import validate_candidate

logger = logging.getLogger(__name__)

# Domains requiring local PostgreSQL — cannot train remotely
_DB_DOMAINS: frozenset[str] = frozenset({"nfl", "mlb", "nhl"})

# Domain → data directories to rsync before remote training
_DOMAIN_DATA_DIRS: dict[str, list[str]] = {
    "crypto": ["data/crypto"],
    "economics": ["data/economics"],
    "equities": ["data/equities"],
    "weather": [],  # fetches live data
}

# Domain-specific train commands
_TRAIN_COMMANDS: dict[str, list[str]] = {
    "crypto": ["uv", "run", "sibyl", "train", "crypto", "--consensus"],
    "nfl": ["uv", "run", "sibyl", "train", "nfl"],
    "nhl": ["uv", "run", "sibyl", "train", "nhl"],
    "mlb": ["uv", "run", "sibyl", "train", "mlb"],
    "weather": ["uv", "run", "sibyl", "train", "weather"],
    "equities": ["uv", "run", "sibyl", "train", "equities"],
    # Economics uses Bayesian recalibration, not XGBoost retrain
    "economics": ["uv", "run", "sibyl", "train", "economics", "--bayesian"],
}


def _get_train_command(domain: str, output_dir: str) -> list[str]:
    """Build the training subprocess command for a domain."""
    base = _TRAIN_COMMANDS.get(domain)
    if base is None:
        msg = f"No train command defined for domain '{domain}'"
        raise ValueError(msg)
    return [*base, "--output", output_dir]


def _find_candidate_metrics(output_dir: Path) -> dict[str, Any] | None:
    """Load candidate model metrics from training output directory."""
    # Try metrics.json first (crypto), then metadata.json (sports)
    for name in ("metrics.json", "metadata.json"):
        path = output_dir / name
        if path.exists():
            try:
                data = json.loads(path.read_text())
                # metadata.json nests metrics under "metrics" key
                if name == "metadata.json" and "metrics" in data:
                    metrics = dict(data["metrics"])
                    metrics["n_features"] = data.get("n_features", 0)
                    return metrics
                return dict(data)
            except (json.JSONDecodeError, OSError):
                logger.warning("Failed to read %s", path)
    return None


class SupervisorRetrainer:
    """Process pending refits: train → validate → deploy."""

    def __init__(
        self,
        config: SupervisorConfig | None = None,
    ) -> None:
        self._config = config or SupervisorConfig()

    def process_queue(self) -> dict[str, Any]:
        """Process the highest-priority pending refit.

        Returns a summary dict for logging / CLI display.

        Locking strategy: hold the file lock only during short state
        mutations (check busy / pop refit / record results).  The actual
        training subprocess runs *outside* the lock so the watcher and
        analyst are not blocked for the entire training duration.
        """
        # ── Phase 1: pop a refit (short lock) ──────────────────────────
        with locked_state(
            self._config.state_path,
            expire_stale_retraining=True,
        ) as state:
            # Don't start if something is already retraining
            if state.active_retraining is not None:
                pid = state.active_retraining.get("pid")
                if pid and _is_process_running(pid):
                    domain = state.active_retraining.get("domain")
                    return {
                        "status": "busy",
                        "detail": f"Retrain already active for {domain}",
                    }
                # Stale lock — clear it (also handled by expire_stale_retraining)
                state.active_retraining = None

            refit = state.pop_highest_confidence_refit()
            if refit is None:
                return {"status": "empty", "detail": "No pending refits"}

            domain = refit.domain
            # The retrain freeze (monday audit S5, R1 W1): this path trains and then
            # PROMOTES, so a frozen domain is never dispatched, and a freeze config that
            # cannot be loaded refuses too. The refit is recorded, not silently dropped.
            from sibyl.autopilot.retrain_freeze import FreezeConfigUnavailable, current_freeze

            try:
                freeze = current_freeze(domain)
            except FreezeConfigUnavailable as exc:
                logger.error("Not retraining %s: %s", domain, exc)
                state.record_refit_completion(
                    {
                        "domain": domain,
                        "status": "freeze_config_unavailable",
                        "detail": str(exc),
                        "completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                return {"status": "freeze_config_unavailable", "domain": domain, "detail": str(exc)}
            if freeze is not None:
                logger.warning("Not retraining %s: %s", domain, freeze.message)
                state.record_refit_completion(
                    {
                        "domain": domain,
                        "status": freeze.decision,
                        "detail": freeze.message,
                        "completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                return {"status": freeze.decision, "domain": domain, "detail": freeze.message}

            output_dir = Path(f"models/{domain}_staged")
            output_dir.mkdir(parents=True, exist_ok=True)

            # Get production model metrics for comparison
            from sibyl.models.registry import ModelRegistry

            registry = ModelRegistry()
            prod_entry = registry.get_production(domain)
            prod_metrics = prod_entry.metrics if prod_entry else None

            # Snapshot pre-metrics
            pre_metrics: dict[str, Any] = {
                "accuracy_posterior": refit.accuracy_posterior,
                "n_observations": refit.n_observations,
            }
            if prod_entry and prod_metrics is not None:
                pre_metrics["production_accuracy"] = prod_metrics.get("accuracy")
                pre_metrics["production_auc"] = prod_metrics.get("auc") or prod_metrics.get(
                    "roc_auc"
                )

            if self._config.dry_run:
                logger.info(
                    "DRY RUN: would retrain %s (reason: %s)",
                    domain,
                    refit.reason,
                )
                cmd = _get_train_command(domain, str(output_dir))
                # state.save happens on context exit
                return {
                    "status": "dry_run",
                    "domain": domain,
                    "reason": refit.reason,
                    "command": " ".join(cmd),
                }

            # Run training subprocess
            try:
                cmd = _get_train_command(domain, str(output_dir))
            except ValueError as e:
                logger.error("Cannot retrain: %s", e)
                # state.save happens on context exit
                return {"status": "error", "detail": str(e)}

            state.active_retraining = {
                "domain": domain,
                "started_at": datetime.now(UTC).isoformat(),
            }
            # state.save happens on context exit (persists active_retraining)

        # ── Phase 2: run training (NO lock held) ───────────────────────
        rt = self._config.remote_training
        use_remote = rt.enabled and domain not in _DB_DOMAINS

        if use_remote:
            logger.info("Starting remote retrain for %s on %s", domain, rt.host)
        else:
            if rt.enabled and domain in _DB_DOMAINS:
                logger.info("Domain %s requires PostgreSQL — training locally", domain)
            logger.info("Starting retrain for %s: %s", domain, " ".join(cmd))

        try:
            if use_remote:
                result = self._run_remote_training(domain, output_dir)
            else:
                result = self._run_local_training(cmd)
        except subprocess.TimeoutExpired:
            logger.error("Retrain for %s timed out", domain)
            with locked_state(self._config.state_path) as state:
                state.active_retraining = None
            return {"status": "timeout", "domain": domain}
        except OSError as e:
            logger.error("Retrain subprocess failed: %s", e)
            with locked_state(self._config.state_path) as state:
                state.active_retraining = None
            return {"status": "error", "domain": domain, "detail": str(e)}
        except Exception as e:
            logger.error("Unexpected retrain error for %s: %s", domain, e)
            with locked_state(self._config.state_path) as state:
                state.active_retraining = None
            return {"status": "error", "domain": domain, "detail": str(e)}

        # ── Phase 3: record results (short lock) ──────────────────────
        with locked_state(self._config.state_path) as state:
            state.active_retraining = None

            if result.returncode != 0:
                logger.error(
                    "Retrain for %s failed (rc=%d): %s",
                    domain,
                    result.returncode,
                    result.stderr[-500:],
                )
                state.record_refit_completion(
                    {
                        "domain": domain,
                        "status": "train_failed",
                        "returncode": result.returncode,
                        "stderr": result.stderr[-500:],
                        "completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                return {"status": "train_failed", "domain": domain}

            # Load candidate metrics
            candidate_metrics = _find_candidate_metrics(output_dir)
            if candidate_metrics is None:
                logger.error("No metrics found in %s after training", output_dir)
                state.record_refit_completion(
                    {
                        "domain": domain,
                        "status": "no_metrics",
                        "completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                return {"status": "no_metrics", "domain": domain}

            # Validate candidate
            validation = validate_candidate(candidate_metrics, prod_metrics)

            if not validation.passed:
                failed_checks = [c["name"] for c in validation.checks if not c["passed"]]
                logger.warning(
                    "Candidate for %s FAILED validation: %s",
                    domain,
                    failed_checks,
                )
                state.record_refit_completion(
                    {
                        "domain": domain,
                        "status": "validation_failed",
                        "failed_checks": failed_checks,
                        "candidate_metrics": candidate_metrics,
                        "completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                return {
                    "status": "validation_failed",
                    "domain": domain,
                    "failed_checks": failed_checks,
                }

            # Deploy: register + promote
            self._deploy_model(domain, output_dir, candidate_metrics, registry)

            # Set cooldown
            cooldown_hours = self._config.domain_cooldown_hours.get(domain, 72)
            cooldown_until = datetime.now(UTC) + timedelta(hours=cooldown_hours)
            state.set_cooldown(domain, cooldown_until.isoformat())

            # Record intervention
            intervention = Intervention(
                timestamp=datetime.now(UTC).isoformat(),
                domain=domain,
                trigger="refit_accuracy",
                action="retrain",
                details={
                    "reason": refit.reason,
                    "confidence": refit.confidence,
                    "output_dir": str(output_dir),
                },
                pre_metrics=pre_metrics,
            )
            state.record_intervention(intervention)

            state.record_refit_completion(
                {
                    "domain": domain,
                    "status": "deployed",
                    "candidate_metrics": candidate_metrics,
                    "completed_at": datetime.now(UTC).isoformat(),
                }
            )
            # state.save happens on context exit

        # Signal trader to reload (SIGUSR1 if running)
        self._signal_trader_reload(domain)

        return {
            "status": "deployed",
            "domain": domain,
            "candidate_metrics": candidate_metrics,
        }

    # ── Local / remote training helpers ────────────────────────────────

    def _run_local_training(
        self,
        cmd: list[str],
    ) -> subprocess.CompletedProcess[str]:
        """Run training as a local subprocess.

        Uses ``Popen`` so the child PID can be recorded in
        ``active_retraining`` for stale-lock detection.
        """
        # Use start_new_session instead of preexec_fn to avoid potential
        # deadlocks from forking a multi-threaded process.  The nice value
        # is applied after process creation via os.setpriority.
        nice_value = self._config.retrain_nice
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        # Apply nice value to the child process
        try:
            os.setpriority(os.PRIO_PROCESS, proc.pid, nice_value)
        except OSError:
            logger.debug("Could not set nice=%d for pid %d", nice_value, proc.pid)

        # Store the real child PID (not the supervisor's own PID)
        # Quick lock to update pid in persisted state
        with locked_state(self._config.state_path) as state:
            if state.active_retraining is not None:
                state.active_retraining["pid"] = proc.pid

        try:
            stdout, stderr = proc.communicate(timeout=3600)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise

        return subprocess.CompletedProcess(
            args=cmd,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )

    def _build_ssh_cmd(self, remote_cmd: str) -> list[str]:
        """Assemble an SSH command list from RemoteTrainingConfig."""
        rt = self._config.remote_training
        parts = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
        ]
        if rt.key_path:
            parts.extend(["-i", rt.key_path])
        if rt.port != 22:
            parts.extend(["-p", str(rt.port)])
        parts.append(f"{rt.user}@{rt.host}")
        parts.append(remote_cmd)
        return parts

    def _check_remote_available(self) -> bool:
        """Check SSH connectivity to the remote host."""
        try:
            result = subprocess.run(
                self._build_ssh_cmd("echo ok"),
                capture_output=True,
                text=True,
                timeout=15,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    def _sync_training_data(self, domain: str) -> bool:
        """Rsync training data directories to the remote host."""
        rt = self._config.remote_training
        dirs = _DOMAIN_DATA_DIRS.get(domain, [])
        if not dirs:
            return True

        for data_dir in dirs:
            if not Path(data_dir).exists():
                logger.warning("Data dir %s does not exist, skipping sync", data_dir)
                continue
            # Ensure trailing slash so rsync copies contents into the same path
            src = data_dir.rstrip("/") + "/"
            dest = f"{rt.user}@{rt.host}:{rt.remote_project_dir}/{data_dir}/"
            rsync_cmd = ["rsync", "-az", "--delete"]
            if rt.key_path:
                rsync_cmd.extend(["-e", f"ssh -i {rt.key_path} -p {rt.port}"])
            elif rt.port != 22:
                rsync_cmd.extend(["-e", f"ssh -p {rt.port}"])
            rsync_cmd.extend([src, dest])

            try:
                result = subprocess.run(
                    rsync_cmd,
                    capture_output=True,
                    text=True,
                    timeout=rt.sync_timeout,
                )
                if result.returncode != 0:
                    logger.error("rsync %s failed: %s", data_dir, result.stderr[-300:])
                    return False
            except (subprocess.TimeoutExpired, OSError) as e:
                logger.error("rsync %s error: %s", data_dir, e)
                return False

        return True

    def _fetch_artifacts(self, domain: str, local_output_dir: Path) -> bool:
        """Rsync trained model artifacts from remote back to local."""
        rt = self._config.remote_training
        remote_staged = f"{rt.user}@{rt.host}:{rt.remote_project_dir}/models/{domain}_staged/"
        local_target = str(local_output_dir) + "/"

        rsync_cmd = ["rsync", "-az"]
        if rt.key_path:
            rsync_cmd.extend(["-e", f"ssh -i {rt.key_path} -p {rt.port}"])
        elif rt.port != 22:
            rsync_cmd.extend(["-e", f"ssh -p {rt.port}"])
        rsync_cmd.extend([remote_staged, local_target])

        try:
            result = subprocess.run(
                rsync_cmd,
                capture_output=True,
                text=True,
                timeout=rt.sync_timeout,
            )
            if result.returncode != 0:
                logger.error("Artifact fetch failed: %s", result.stderr[-300:])
                return False
            return True
        except (subprocess.TimeoutExpired, OSError) as e:
            logger.error("Artifact fetch error: %s", e)
            return False

    def _run_remote_training(
        self,
        domain: str,
        output_dir: Path,
    ) -> subprocess.CompletedProcess[str]:
        """Full remote training dispatch: check → sync → train → fetch.

        Falls back to local training if the remote is unreachable or sync fails.
        """
        rt = self._config.remote_training
        cmd = _get_train_command(domain, str(output_dir))

        # 1. Check connectivity
        if not self._check_remote_available():
            logger.warning(
                "Remote %s unreachable — falling back to local training",
                rt.host,
            )
            return self._run_local_training(cmd)

        # 2. Sync data
        if rt.sync_data and not self._sync_training_data(domain):
            logger.warning("Data sync to %s failed — falling back to local", rt.host)
            return self._run_local_training(cmd)

        # 3. Run training via SSH
        remote_output = f"{rt.remote_project_dir}/models/{domain}_staged"
        q_project_dir = shlex.quote(rt.remote_project_dir)
        q_python = shlex.quote(rt.remote_python)
        q_domain = shlex.quote(domain)
        q_output = shlex.quote(remote_output)
        remote_train_cmd = (
            f"cd {q_project_dir} && {q_python} sibyl train {q_domain} --output {q_output}"
        )
        if domain == "crypto":
            remote_train_cmd = remote_train_cmd.replace(
                f"train {q_domain}",
                f"train {q_domain} --consensus",
            )

        ssh_cmd = self._build_ssh_cmd(remote_train_cmd)
        logger.info("Remote training: %s", " ".join(ssh_cmd))

        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            text=True,
            timeout=rt.train_timeout,
        )

        if result.returncode != 0:
            logger.error(
                "Remote training for %s failed (rc=%d): %s",
                domain,
                result.returncode,
                result.stderr[-500:],
            )
            return result

        # 4. Fetch artifacts back
        if not self._fetch_artifacts(domain, output_dir):
            # Return a synthetic failure so the caller treats it as train_failed
            return subprocess.CompletedProcess(
                args=ssh_cmd,
                returncode=1,
                stdout="",
                stderr="Artifact fetch from remote failed",
            )

        logger.info("Remote training for %s completed successfully", domain)
        return result

    def _deploy_model(
        self,
        domain: str,
        output_dir: Path,
        metrics: dict[str, Any],
        registry: Any,
    ) -> None:
        """Register and promote a validated candidate model."""
        from sibyl.models.registry import ModelEntry

        # Determine next version
        prod = registry.get_production(domain)
        next_version = (prod.version + 1) if prod else 1

        model_id = f"{domain}_v{next_version}"
        entry = ModelEntry(
            model_id=model_id,
            domain=domain,
            version=next_version,
            path=str(output_dir),
            status="staging",
            trained_at=datetime.now(UTC).isoformat(),
            registered_at=datetime.now(UTC).isoformat(),
            n_features=metrics.get("n_features", 0),
            metrics=metrics,
        )
        registry.register(entry)
        registry.promote(model_id, to_status="production")
        logger.info("Deployed %s as production for %s", model_id, domain)

        # P0-7: emit chat-action so operators see retrainer-driven auto-
        # promotes in the portal's "Recent" pane (separate from
        # tournament auto-promotes which the EquityTournament emits).
        # Best-effort; failure must not block the deploy.
        try:
            from sibyl.chat_ops.actions import ChatActions

            ChatActions().record_auto_executed(
                kind="PROMOTE",
                payload={
                    "model_id": model_id,
                    "target_status": "production",
                    "domain": domain,
                    "version": next_version,
                    "candidate_metrics": metrics,
                    "output_dir": str(output_dir),
                },
                actor="auto:supervisor_retrainer",
                outcome={"promoted_to": "production"},
            )
        except Exception:  # noqa: BLE001 — never block the deploy
            logger.debug("chat-action emit failed", exc_info=True)

    def _signal_trader_reload(self, domain: str) -> None:
        """Send SIGUSR1 to paper trader PID if found in paper state."""
        pid_file = Path(f"data/paper_{domain}_pid")
        if not pid_file.exists():
            return
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGUSR1)
            logger.info("Sent SIGUSR1 to trader PID %d for %s", pid, domain)
        except (ValueError, OSError, ProcessLookupError):
            logger.debug("Could not signal trader for %s", domain)


def _is_process_running(pid: int) -> bool:
    """Check if a process is still running."""
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
