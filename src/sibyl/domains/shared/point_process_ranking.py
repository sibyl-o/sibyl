"""Hawkes point process team ranking model.

Models game outcomes as self-exciting point processes where recent wins
increase the probability of future wins. Teams with winning streaks
have elevated intensity (momentum), while cold teams decay toward
baseline.

The exponential kernel gives tractable intensity computation:

    lambda(t) = mu + alpha * sum_{t_i < t} exp(-beta * (t - t_i))

where t_i are the timestamps of past wins for that team.

Key properties:
- branching_ratio = alpha / beta: must be < 1 for stationarity
- intensity decays exponentially between wins
- rank_score = intensity at evaluation time (higher = stronger)

Reference: Bacry, Mastromatteo & Muzy 2015 "Hawkes Processes in Finance"
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class PointProcessConfig:
    """Configuration for the Hawkes point process ranking model."""

    decay_rate: float = 0.05  # beta: exponential decay of excitation
    baseline_intensity: float = 0.5  # mu: base event rate
    excitation_strength: float = 0.03  # alpha: jump per win event
    max_history: int = 100  # max events to consider per team
    branching_ratio_cap: float = 0.9  # stability constraint (alpha/beta < cap)

    def __post_init__(self) -> None:
        if self.decay_rate <= 0:
            raise ValueError("decay_rate must be positive")
        if self.baseline_intensity < 0:
            raise ValueError("baseline_intensity must be non-negative")
        if self.excitation_strength < 0:
            raise ValueError("excitation_strength must be non-negative")
        if self.max_history < 1:
            raise ValueError("max_history must be >= 1")
        if not 0 < self.branching_ratio_cap <= 1.0:
            raise ValueError("branching_ratio_cap must be in (0, 1]")


@dataclass
class PointProcessRanking:
    """A single team's Hawkes-based ranking."""

    team: str
    intensity: float  # current Hawkes intensity
    baseline: float  # mu (baseline rate)
    excitation: float  # intensity - baseline (contribution from recent wins)
    branching_ratio: float  # alpha/beta (<1 = stable)
    rank_score: float  # intensity-based ranking value


class PointProcessRankingModel:
    """Hawkes self-exciting point process model for team rankings.

    Teams accumulate intensity from wins. Each win generates an
    excitation that decays exponentially over time. Teams with
    recent winning streaks have higher intensity and are ranked
    higher.

    Usage::

        model = PointProcessRankingModel()
        events = [
            {"team": "KC", "timestamp": 1.0, "outcome": 1},
            {"team": "KC", "timestamp": 2.0, "outcome": 1},
            {"team": "BUF", "timestamp": 1.5, "outcome": 0},
        ]
        model.fit(events)
        rankings = model.rank(["KC", "BUF"], as_of=3.0)
    """

    def __init__(self, config: PointProcessConfig | None = None) -> None:
        self._config = config or PointProcessConfig()
        self._events: dict[str, list[dict]] = {}
        self._win_times: dict[str, np.ndarray] = {}
        self._effective_alpha = self._config.excitation_strength

        # Enforce branching ratio cap: alpha/beta < cap
        max_alpha = self._config.branching_ratio_cap * self._config.decay_rate
        if self._effective_alpha > max_alpha:
            logger.warning(
                "capping_excitation_strength",
                original=self._config.excitation_strength,
                capped=max_alpha,
                branching_ratio_cap=self._config.branching_ratio_cap,
            )
            self._effective_alpha = max_alpha

    @property
    def config(self) -> PointProcessConfig:
        """Return the model configuration."""
        return self._config

    @property
    def teams(self) -> list[str]:
        """Return list of known teams."""
        return list(self._events.keys())

    def fit(self, events: list[dict]) -> None:
        """Ingest game events and build per-team win timelines.

        Args:
            events: List of event dicts with keys:
                - team (str): team identifier
                - timestamp (float): event time
                - outcome (int/float): 1 = win, 0 = loss
        """
        self._events.clear()
        self._win_times.clear()

        if not events:
            return

        # Group events by team
        for event in events:
            team = event["team"]
            if team not in self._events:
                self._events[team] = []
            self._events[team].append(event)

        # Sort and extract win timestamps per team
        for team, team_events in self._events.items():
            team_events.sort(key=lambda e: e["timestamp"])

            # Truncate to max_history most recent events
            if len(team_events) > self._config.max_history:
                team_events[:] = team_events[-self._config.max_history :]

            # Extract only win timestamps
            win_ts = [
                e["timestamp"]
                for e in team_events
                if e.get("outcome", 0) == 1
            ]
            self._win_times[team] = np.array(win_ts, dtype=np.float64)

        logger.info(
            "point_process_fit",
            n_teams=len(self._events),
            n_events=len(events),
        )

    def intensity(self, team: str, t: float) -> float:
        """Compute the Hawkes intensity for a team at time t.

        Args:
            team: Team identifier.
            t: Evaluation time.

        Returns:
            Hawkes intensity lambda(t) = mu + alpha * sum(exp(-beta*(t-t_i)))
            for all win times t_i < t.
        """
        win_times = self._win_times.get(team)
        if win_times is None or len(win_times) == 0:
            return self._config.baseline_intensity

        return self._hawkes_intensity(win_times, t)

    def _hawkes_intensity(self, event_times: np.ndarray, t: float) -> float:
        """Compute Hawkes intensity from win event times.

        lambda(t) = mu + alpha * sum_{t_i < t} exp(-beta * (t - t_i))

        Args:
            event_times: Sorted array of win timestamps.
            t: Evaluation time.

        Returns:
            Intensity value at time t.
        """
        mu = self._config.baseline_intensity
        alpha = self._effective_alpha
        beta = self._config.decay_rate

        # Only consider events before time t
        mask = event_times < t
        past_events = event_times[mask]

        if len(past_events) == 0:
            return mu

        # Vectorized excitation computation
        dt = t - past_events
        excitation = alpha * float(np.sum(np.exp(-beta * dt)))

        return mu + excitation

    def excitation(self, team: str, t: float) -> float:
        """Compute the excitation component (intensity - baseline) for a team.

        Args:
            team: Team identifier.
            t: Evaluation time.

        Returns:
            Excitation value (>= 0). Zero if no recent wins.
        """
        return self.intensity(team, t) - self._config.baseline_intensity

    def branching_ratio(self, team: str) -> float:
        """Compute the branching ratio alpha/beta for a team.

        The branching ratio measures endogeneity: what fraction of
        events are self-excited vs. exogenous. Must be < 1 for
        stationarity.

        Returns:
            Branching ratio (capped at branching_ratio_cap).
        """
        beta = self._config.decay_rate
        if beta <= 0:
            return float("inf")
        ratio = self._effective_alpha / beta
        return min(ratio, self._config.branching_ratio_cap)

    def rank(
        self,
        teams: list[str],
        as_of: float,
    ) -> list[PointProcessRanking]:
        """Rank teams by Hawkes intensity at a given time.

        Args:
            teams: List of team identifiers to rank.
            as_of: Evaluation time for computing intensities.

        Returns:
            List of PointProcessRanking, sorted by intensity (descending).
        """
        rankings: list[PointProcessRanking] = []

        for team in teams:
            lam = self.intensity(team, as_of)
            exc = lam - self._config.baseline_intensity
            br = self.branching_ratio(team)

            rankings.append(
                PointProcessRanking(
                    team=team,
                    intensity=lam,
                    baseline=self._config.baseline_intensity,
                    excitation=exc,
                    branching_ratio=br,
                    rank_score=lam,
                )
            )

        # Sort descending by intensity
        rankings.sort(key=lambda r: r.intensity, reverse=True)
        return rankings

    def snapshot(self) -> dict:
        """Return a serializable snapshot of the model state."""
        return {
            "config": {
                "decay_rate": self._config.decay_rate,
                "baseline_intensity": self._config.baseline_intensity,
                "excitation_strength": self._config.excitation_strength,
                "max_history": self._config.max_history,
                "branching_ratio_cap": self._config.branching_ratio_cap,
            },
            "effective_alpha": self._effective_alpha,
            "teams": {
                team: {
                    "n_events": len(self._events.get(team, [])),
                    "n_wins": len(self._win_times.get(team, [])),
                    "win_times": self._win_times.get(
                        team, np.array([])
                    ).tolist(),
                }
                for team in self._events
            },
        }

    def save(self, path: Path) -> None:
        """Save model state to a JSON file."""
        path.write_text(json.dumps(self.snapshot(), indent=2))

    @classmethod
    def load(cls, path: Path) -> PointProcessRankingModel:
        """Load model state from a JSON file."""
        data = json.loads(path.read_text())
        cfg = PointProcessConfig(**data["config"])
        model = cls(config=cfg)

        for team, tdata in data["teams"].items():
            model._win_times[team] = np.array(
                tdata["win_times"], dtype=np.float64
            )
            # Reconstruct minimal events list for team tracking
            model._events[team] = [
                {"team": team, "timestamp": ts, "outcome": 1}
                for ts in tdata["win_times"]
            ]

        model._effective_alpha = data.get(
            "effective_alpha", cfg.excitation_strength
        )
        return model
