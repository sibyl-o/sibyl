"""Thompson sampling for leader allocation in copy trading.

Each leader is modeled as a Beta-distributed bandit arm. On each
signal, we sample from Beta(alpha, beta) and use the sample as a
Kelly multiplier. This naturally explores unknown leaders (high
variance) and exploits proven ones (high mean, low variance).

Unlike the BayesianLeaderBelief in leader_settlement_tracker.py
which uses the *mean* of the posterior for sizing, Thompson sampling
uses a *sample* — adding beneficial exploration noise for uncertain
leaders.

Reference: Thompson (1933), "On the likelihood that one unknown
probability exceeds another in view of the evidence of two samples."
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class BetaPosterior:
    """Beta posterior for a single leader arm."""

    alpha: float = 2.0  # Prior wins + 2
    beta: float = 2.0  # Prior losses + 2

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def n_updates(self) -> int:
        return int(self.alpha + self.beta - 4)

    def to_dict(self) -> dict[str, float]:
        return {"alpha": self.alpha, "beta": self.beta}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BetaPosterior:
        return cls(alpha=float(d["alpha"]), beta=float(d["beta"]))


class LeaderBanditSelector:
    """Thompson sampling for leader allocation.

    Each leader is a Beta-distributed arm. On each signal,
    sample from Beta(alpha, beta) and use as Kelly multiplier.
    This naturally explores unknown leaders (high variance)
    and exploits proven ones (high mean, low variance).

    The key difference from BayesianLeaderBelief: beliefs use the
    *mean* (deterministic), Thompson uses a *sample* (stochastic).
    For unknown leaders (Beta(2,2)), samples spread across [0,1];
    for proven leaders (Beta(20,5)), samples cluster near 0.8.
    """

    def __init__(self, seed: int | None = None) -> None:
        self._arms: dict[str, BetaPosterior] = {}
        self._rng = np.random.default_rng(seed)

    def sample_weight(self, wallet: str) -> float:
        """Draw from Beta posterior — used as Kelly multiplier.

        Unknown leaders (Beta(2,2)) produce high-variance samples,
        naturally limiting their allocation while allowing discovery.
        """
        arm = self._arms.get(wallet)
        if arm is None:
            arm = BetaPosterior()
            self._arms[wallet] = arm
        return float(self._rng.beta(arm.alpha, arm.beta))

    def update(self, wallet: str, win: bool) -> None:
        """Update arm after settlement."""
        arm = self._arms.get(wallet)
        if arm is None:
            arm = BetaPosterior()
            self._arms[wallet] = arm
        if win:
            arm.alpha += 1.0
        else:
            arm.beta += 1.0

    def get_arm(self, wallet: str) -> BetaPosterior:
        """Get or create posterior for a wallet."""
        if wallet not in self._arms:
            self._arms[wallet] = BetaPosterior()
        return self._arms[wallet]

    @property
    def tracked_leaders(self) -> int:
        return len(self._arms)

    def summary(self) -> list[dict[str, Any]]:
        """Return summary stats for all arms, sorted by mean descending."""
        return sorted(
            [
                {
                    "wallet": w,
                    "mean": round(arm.mean, 4),
                    "alpha": arm.alpha,
                    "beta": arm.beta,
                    "n_updates": arm.n_updates,
                }
                for w, arm in self._arms.items()
            ],
            key=lambda x: x["mean"],
            reverse=True,
        )

    # -- Persistence --------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save bandit state to JSON."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {w: arm.to_dict() for w, arm in self._arms.items()}
        path.write_text(json.dumps(data, indent=2))

    def load(self, path: str | Path) -> None:
        """Load bandit state from JSON."""
        path = Path(path)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            for w, v in data.items():
                self._arms[w] = BetaPosterior.from_dict(v)
            logger.info("Loaded %d leader bandit arms from %s", len(self._arms), path)
        except Exception as e:
            logger.warning("Failed to load leader bandit: %s", e)
