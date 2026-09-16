"""Calibration-drift auto-refit pipeline.

Listens to settlement events, tracks per-domain rolling calibration
metrics (mean predicted prob vs base rate, ECE proxy, Brier delta vs a
trailing-window baseline). When degradation crosses a threshold AND the
domain hasn't been refit recently, spawns ``scripts/refit_beta_cal.py
--domain X --apply`` as a subprocess. The refit script's built-in
held-out OOS gate (May 2 audit P1 work) decides whether the new
calibrator artifact actually replaces the production one. Failed gates
just log a CRITICAL alert; nothing is overwritten without OOS evidence.

Why a separate subscriber from CalibrationDriftDetector:
    CalibrationDriftDetector publishes ``drift_detected`` anomalies to
    the research-queue (via AnomalyToTicketSubscriber) — those become
    HYPOTHESIS tickets for analyst review. This module is the
    *automated-action* path: it reacts inline to keep production
    calibration tight without operator intervention. Rate-limited to
    one refit attempt per domain per ``min_refit_interval_seconds``
    (default 86400 = 24h) so a single drift episode doesn't hammer
    the trainer.

Wired via ``cli/factory.create_settlement_subscribers()``.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class _DomainState:
    """Per-domain rolling calibration tracking."""

    # Fixed-size deque of recent settlement (prob_yes, outcome) pairs.
    # 200 is small enough to react within ~1 day at typical settlement rates,
    # large enough to dampen single-event noise.
    history: deque = field(default_factory=lambda: deque(maxlen=200))
    # Per-domain monotonic timestamp of the last refit attempt (success or
    # gate-rejected). Rate-limits subprocess spawns.
    last_refit_attempt_at: float = 0.0


@dataclass
class CalibrationDriftAutoRefitConfig:
    """Tunables for the auto-refit subscriber."""

    # Trigger refit when |mean_pred - base_rate| exceeds this on the
    # rolling window. 0.05 catches a 5pp systematic miscalibration —
    # noticeable but not flaky on small samples.
    max_mean_pred_delta: float = 0.05
    # Trigger refit when rolling Brier exceeds this absolute value.
    # 0.30 is the "confident-wrong" threshold — sustained predictions
    # that confidently disagree with outcomes. Note that max-entropy
    # 0.5-on-balanced-stream gives Brier = 0.25 exactly, so any
    # threshold ≤ 0.25 triggers on honest-uncertain models. The
    # primary drift signal is mean_pred_delta (above); Brier here is
    # a backstop for the confident-wrong failure mode.
    max_brier_threshold: float = 0.30
    # Minimum window size before drift is even checked. Smaller windows
    # are too noisy.
    min_window: int = 50
    # Subprocess rate limit per domain (seconds). 86400 = 24h.
    min_refit_interval_seconds: float = 86400.0
    # Subprocess wall-clock cap (seconds). 600 = 10min — generous for
    # the replay + fit + OOS check (typically completes in 2-3min).
    refit_subprocess_timeout_s: float = 600.0
    # Per-attempt result log path (append-only JSONL).
    audit_log_path: Path = Path("data/calibration_drift_refits.jsonl")
    # Domains the subscriber refits for. Domains not in this set are
    # ignored — keeps the auto-refit out of research-only paths.
    enabled_domains: frozenset[str] = frozenset({"nhl", "mlb", "nfl"})
    # Path to the refit script. Allows test override.
    refit_script: Path = Path("scripts/refit_beta_cal.py")


class CalibrationDriftAutoRefitSubscriber:
    """SettlementSubscriber that auto-refits Beta calibrators on drift.

    Pure side-effect class — exposes no state externally beyond what the
    audit log records. Failed refit gates leave the production artifact
    untouched (the script's built-in OOS check is the safety belt).
    """

    def __init__(
        self,
        config: CalibrationDriftAutoRefitConfig | None = None,
        *,
        # Subprocess runner is injectable for testing — production passes
        # subprocess.run; tests pass a stub that records invocations.
        runner: object | None = None,
    ) -> None:
        self.config = config or CalibrationDriftAutoRefitConfig()
        self._states: dict[str, _DomainState] = {}
        # Default to subprocess.run; tests can pass a callable.
        self._runner = runner if runner is not None else subprocess.run

    # -- SettlementSubscriber protocol -----------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        domain = event.domain
        if domain not in self.config.enabled_domains:
            return

        p_yes = event.prob_yes
        if p_yes is None:
            return

        state = self._states.setdefault(domain, _DomainState())
        state.history.append((float(p_yes), int(bool(event.outcome))))

        if len(state.history) < self.config.min_window:
            return

        metrics = self._compute_metrics(state)
        if not self._is_drifting(metrics):
            return

        # Rate-limit subprocess spawns. ``last_refit_attempt_at == 0.0`` is
        # the never-attempted sentinel — any short process uptime (e.g. on
        # a freshly-booted box, or in unit tests where ``time.monotonic()``
        # is only a few thousand seconds) would otherwise satisfy
        # ``now - 0.0 < 86400`` and indefinitely block the *first* refit,
        # which is the one that matters most. Skip the rate-limit check
        # for the first attempt; subsequent ones gate on the real interval.
        now = time.monotonic()
        if (
            state.last_refit_attempt_at > 0.0
            and now - state.last_refit_attempt_at < self.config.min_refit_interval_seconds
        ):
            logger.debug(
                "calibration_drift: %s drifted but refit was attempted recently "
                "(%ds ago); skipping",
                domain,
                int(now - state.last_refit_attempt_at),
            )
            return

        state.last_refit_attempt_at = now
        self._trigger_refit(domain, metrics)

    # -- Drift detection ------------------------------------------------

    def _compute_metrics(self, state: _DomainState) -> dict[str, float]:
        """Rolling-window metrics on (prob_yes, outcome) history."""
        n = len(state.history)
        sum_pred = 0.0
        sum_outcome = 0.0
        sum_sq_err = 0.0
        for pred, outcome in state.history:
            sum_pred += pred
            sum_outcome += outcome
            sum_sq_err += (pred - outcome) ** 2
        return {
            "n": float(n),
            "mean_pred": sum_pred / n,
            "base_rate": sum_outcome / n,
            "brier": sum_sq_err / n,
        }

    def _is_drifting(self, metrics: dict[str, float]) -> bool:
        """Combined drift trigger: either prediction-bias OR absolute Brier."""
        mean_pred_delta = abs(metrics["mean_pred"] - metrics["base_rate"])
        if mean_pred_delta > self.config.max_mean_pred_delta:
            return True
        if metrics["brier"] > self.config.max_brier_threshold:
            return True
        return False

    # -- Refit pipeline -------------------------------------------------

    def _trigger_refit(self, domain: str, metrics: dict[str, float]) -> None:
        """Spawn refit_beta_cal.py --apply and log the outcome."""
        cmd = [
            "python",
            str(self.config.refit_script),
            "--domain",
            domain,
            "--apply",
        ]
        logger.warning(
            "calibration_drift: %s drifting (mean_pred=%.3f base_rate=%.3f "
            "brier=%.4f n=%d) — invoking refit",
            domain,
            metrics["mean_pred"],
            metrics["base_rate"],
            metrics["brier"],
            int(metrics["n"]),
        )

        result_summary: dict[str, object] = {
            "domain": domain,
            "trigger_metrics": metrics,
            "command": cmd,
            "started_at": datetime.now(UTC).isoformat(),
        }
        try:
            completed = self._runner(  # type: ignore[operator]
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.refit_subprocess_timeout_s,
            )
            result_summary["returncode"] = getattr(completed, "returncode", None)
            stdout = getattr(completed, "stdout", "") or ""
            stderr = getattr(completed, "stderr", "") or ""
            # Capture last 500 chars of each — enough for the OOS gate
            # verdict line that the script prints.
            result_summary["stdout_tail"] = stdout[-500:]
            result_summary["stderr_tail"] = stderr[-500:]
            result_summary["status"] = "completed"
        except subprocess.TimeoutExpired as exc:
            result_summary["status"] = "timeout"
            result_summary["error"] = str(exc)
            logger.error("calibration_drift: %s refit timed out", domain)
        except Exception as exc:  # noqa: BLE001 — never let refit failure crash the bus
            result_summary["status"] = "exception"
            result_summary["error"] = str(exc)
            logger.exception("calibration_drift: %s refit subprocess failed", domain)
        finally:
            result_summary["finished_at"] = datetime.now(UTC).isoformat()
            self._append_audit(result_summary)

    def _append_audit(self, entry: dict) -> None:
        try:
            self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.config.audit_log_path, "a") as f:
                f.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            logger.debug("calibration_drift: audit append failed", exc_info=True)
