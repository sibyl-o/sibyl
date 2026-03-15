"""Persistent state for the autonomous supervisor.

State lives at ``data/supervisor_state.json``.  All mutations go through
:meth:`SupervisorState.save` / :meth:`SupervisorState.load` for atomicity.

File locking: Use :func:`locked_state` context manager for read-modify-write
cycles.  It acquires an exclusive ``fcntl.flock`` on a ``.lock`` file adjacent
to the state JSON, preventing concurrent watcher/retrainer/analyst corruption.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
from collections.abc import Generator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class PendingRefit:
    """A domain queued for retraining."""

    domain: str
    reason: str
    confidence: float
    accuracy_posterior: float
    n_observations: int
    queued_at: str  # ISO 8601


@dataclass
class Intervention:
    """Record of a supervisor action for meta-learning."""

    timestamp: str
    domain: str
    trigger: str  # "refit_accuracy", "calibration_drift", "emergency_pause"
    action: str  # "retrain", "increase_min_edge", "scale_kelly", "pause"
    details: dict[str, Any] = field(default_factory=dict)
    pre_metrics: dict[str, Any] = field(default_factory=dict)
    post_metrics: dict[str, Any] = field(default_factory=dict)
    outcome: str = "pending"  # "improved" | "worsened" | "neutral" | "pending"


@dataclass
class SupervisorState:
    """Full supervisor state, persisted as JSON."""

    pending_refits: list[PendingRefit] = field(default_factory=list)
    active_retraining: dict[str, Any] | None = None  # domain, started_at, pid
    refit_history: list[dict[str, Any]] = field(default_factory=list)  # last 50
    interventions: list[Intervention] = field(default_factory=list)  # last 100
    domain_cooldowns: dict[str, str] = field(default_factory=dict)  # domain → ISO
    last_watch_cycle: str = ""
    last_analysis: str = ""

    def add_pending_refit(self, refit: PendingRefit) -> None:
        """Add a refit request, deduplicating by domain."""
        # Don't queue if already pending for this domain
        if any(p.domain == refit.domain for p in self.pending_refits):
            logger.info("Refit already pending for %s, skipping", refit.domain)
            return
        self.pending_refits.append(refit)

    def pop_highest_confidence_refit(self) -> PendingRefit | None:
        """Remove and return the highest-confidence pending refit."""
        if not self.pending_refits:
            return None
        self.pending_refits.sort(key=lambda r: r.confidence, reverse=True)
        return self.pending_refits.pop(0)

    def record_intervention(self, intervention: Intervention) -> None:
        """Record an intervention, trimming to last 100."""
        self.interventions.append(intervention)
        if len(self.interventions) > 100:
            self.interventions = self.interventions[-100:]

    def record_refit_completion(self, entry: dict[str, Any]) -> None:
        """Record a completed refit, trimming to last 50."""
        self.refit_history.append(entry)
        if len(self.refit_history) > 50:
            self.refit_history = self.refit_history[-50:]

    def is_cooldown_active(self, domain: str) -> bool:
        """Check if a domain is still in its cooldown period."""
        cooldown_until = self.domain_cooldowns.get(domain)
        if not cooldown_until:
            return False
        try:
            return datetime.now(UTC) < datetime.fromisoformat(cooldown_until)
        except ValueError:
            return False

    def set_cooldown(self, domain: str, until: str) -> None:
        """Set cooldown for a domain (ISO timestamp)."""
        self.domain_cooldowns[domain] = until

    def save(self, path: str | Path) -> None:
        """Atomically persist state to JSON."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
        tmp.rename(path)

    @classmethod
    def load(cls, path: str | Path) -> SupervisorState:
        """Load state from JSON, returning empty state if missing."""
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to load supervisor state from %s", path)
            return cls()

        pending = [PendingRefit(**p) for p in data.get("pending_refits", [])]
        interventions = [Intervention(**i) for i in data.get("interventions", [])]
        return cls(
            pending_refits=pending,
            active_retraining=data.get("active_retraining"),
            refit_history=data.get("refit_history", []),
            interventions=interventions,
            domain_cooldowns=data.get("domain_cooldowns", {}),
            last_watch_cycle=data.get("last_watch_cycle", ""),
            last_analysis=data.get("last_analysis", ""),
        )


# ── File locking ────────────────────────────────────────────────────────

#: Stale retraining locks older than this are auto-expired.
STALE_RETRAINING_HOURS: int = 6


def _lock_path_for(state_path: str | Path) -> Path:
    """Return the ``.lock`` file adjacent to the state JSON."""
    p = Path(state_path)
    return p.with_suffix(".lock")


@contextlib.contextmanager
def locked_state(
    state_path: str | Path,
    *,
    expire_stale_retraining: bool = False,
) -> Generator[SupervisorState, None, None]:
    """Acquire an exclusive file lock, load state, yield it, then save on exit.

    Usage::

        with locked_state(config.state_path) as state:
            state.last_watch_cycle = now()
            # ... mutate state ...
        # state.save() is called automatically on context-manager exit.

    Parameters
    ----------
    state_path:
        Path to the ``supervisor_state.json`` file.
    expire_stale_retraining:
        If *True*, clear ``active_retraining`` when its ``started_at``
        timestamp is older than :data:`STALE_RETRAINING_HOURS`.  Used by
        the retrainer to self-heal from crashed training processes.
    """
    lock_file = _lock_path_for(state_path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    fd = lock_file.open("w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        state = SupervisorState.load(state_path)

        # Auto-expire stale retraining locks
        if expire_stale_retraining and state.active_retraining is not None:
            started_at = state.active_retraining.get("started_at")
            if started_at:
                try:
                    started = datetime.fromisoformat(started_at)
                    if datetime.now(UTC) - started > timedelta(hours=STALE_RETRAINING_HOURS):
                        logger.warning(
                            "Expiring stale active_retraining for %s (started %s)",
                            state.active_retraining.get("domain"),
                            started_at,
                        )
                        state.active_retraining = None
                except (ValueError, TypeError):
                    # Unparseable timestamp — clear it
                    logger.warning("Clearing active_retraining with bad started_at")
                    state.active_retraining = None

        yield state

        state.save(state_path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()
