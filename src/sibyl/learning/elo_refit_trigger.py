"""Sport-specific Elo refit trigger.

Thin subclass of ``BayesianRefitTrigger`` with per-sport accuracy
thresholds.  NFL has the highest bar (0.55) because 17-game seasons
mean each prediction counts more; MLB has the lowest (0.52) because
162 games push the baseline closer to 50/50.
"""

from __future__ import annotations

from typing import Any

from sibyl.learning.refit_trigger import BayesianRefitTrigger


class EloRefitTrigger(BayesianRefitTrigger):
    """Sport-specific defaults for Elo accuracy thresholds."""

    THRESHOLDS: dict[str, float] = {
        "nfl": 0.55,
        "nhl": 0.53,
        "mlb": 0.52,
    }

    def __init__(
        self,
        domain: str,
        accuracy_threshold: float | None = None,
        **kwargs: Any,
    ) -> None:
        threshold = accuracy_threshold or self.THRESHOLDS.get(domain, 0.52)
        super().__init__(
            domain=domain,
            model_name=f"{domain}_elo",
            accuracy_threshold=threshold,
            **kwargs,
        )
