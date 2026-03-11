"""Persistent state for the autonomous supervisor.

State lives at ``data/supervisor_state.json``.  All mutations go through
:meth:`SupervisorState.save` / :meth:`SupervisorState.load` for atomicity.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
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
