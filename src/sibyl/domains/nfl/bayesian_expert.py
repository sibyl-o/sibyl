"""NFL Bayesian expert — hierarchical model with team random effects.

Extends the base BayesianExpert with NFL-specific hierarchical structure:
    win ~ (1|home_team) + (1|away_team) + spread_features + injury_load

The model uses 32 team random intercepts with partial pooling, trained
offline in R via brms. At inference time, team-level random effects are
added to the fixed-effect logits, capturing team-specific strength that
persists beyond what spread_diff and other covariates explain.

Usage:
    from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert

    expert = NFLBayesianExpert.load("models/nfl_v3/bayesian")
    prob = expert.predict_single(
        {"spread_diff": -3.5, "rest_days": 7, "injury_load": 0.12,
         "_home_team": "KC", "_away_team": "BUF"},
        feature_names=["spread_diff", "rest_days", "injury_load"],
    )
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert, _sigmoid  # noqa: F401

logger = logging.getLogger(__name__)

# All 32 NFL teams (used for validation, not required for inference)
NFL_TEAMS = frozenset(
    [
        "ARI",
        "ATL",
        "BAL",
        "BUF",
        "CAR",
        "CHI",
        "CIN",
        "CLE",
        "DAL",
        "DEN",
        "DET",
        "GB",
        "HOU",
        "IND",
        "JAX",
        "KC",
        "LAC",
        "LAR",
        "LV",
        "MIA",
        "MIN",
        "NE",
        "NO",
        "NYG",
        "NYJ",
        "PHI",
        "PIT",
        "SEA",
        "SF",
        "TB",
        "TEN",
        "WAS",
    ]
)


class NFLBayesianExpert(BayesianExpert):
    """NFL hierarchical Bayesian expert with team random intercepts.

    Extends the base class with home_team and away_team random effects
    that shift the logit for each posterior draw. This captures partial-pooling
    team strength estimates from the brms hierarchical model.

    The random effects are stored in ``self._random_effects`` as:
        {"home_team": {"KC": array(n_draws,), ...},
         "away_team": {"KC": array(n_draws,), ...}}

    At inference, the caller passes ``_home_team`` and ``_away_team`` keys
    in the features dict to activate the corresponding random effects.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not self._domain:
            self._domain = "nfl"
        if not self._model_type:
            self._model_type = "nfl_hierarchical_brms"

    def _compute_logits(
        self, X: np.ndarray, features: dict[str, float] | None = None
    ) -> np.ndarray:
        """Compute logits with team random effects added.

        Steps:
            1. Base logits from fixed effects: intercept + X @ beta
            2. Add home_team random intercept (if available)
            3. Add away_team random intercept (if available)

        Parameters
        ----------
        X:
            1-D feature vector (n_features,).
        features:
            Full feature dict; must contain ``_home_team`` and ``_away_team``
            string keys for random effect lookup.

        Returns
        -------
        1-D array of logits (n_draws,).
        """
        logits = super()._compute_logits(X, features)

        if features is None:
            return logits

        # Add home team random effect
        home = str(features.get("_home_team", ""))
        if home and home in self._random_effects.get("home_team", {}):
            logits = logits + self._random_effects["home_team"][home]

        # Add away team random effect
        away = str(features.get("_away_team", ""))
        if away and away in self._random_effects.get("away_team", {}):
            logits = logits + self._random_effects["away_team"][away]

        return logits

    @property
    def home_teams(self) -> list[str]:
        """Return list of home teams with random effects."""
        return sorted(self._random_effects.get("home_team", {}).keys())

    @property
    def away_teams(self) -> list[str]:
        """Return list of away teams with random effects."""
        return sorted(self._random_effects.get("away_team", {}).keys())

    def team_strength(self, team: str, group: str = "home_team") -> float | None:
        """Return posterior mean random effect for a team.

        Parameters
        ----------
        team:
            Team abbreviation (e.g. "KC").
        group:
            Which grouping variable ("home_team" or "away_team").

        Returns
        -------
        Posterior mean of the random intercept, or None if team not found.
        """
        draws = self._random_effects.get(group, {}).get(team)
        if draws is None:
            return None
        return float(np.mean(draws))

    def team_strengths_summary(self) -> dict[str, dict[str, float]]:
        """Return posterior mean random effect for all teams, both groups.

        Returns
        -------
        {"home_team": {"KC": 0.23, ...}, "away_team": {"KC": -0.05, ...}}
        """
        summary: dict[str, dict[str, float]] = {}
        for group_var in ("home_team", "away_team"):
            group_data = self._random_effects.get(group_var, {})
            summary[group_var] = {
                team: float(np.mean(draws)) for team, draws in sorted(group_data.items())
            }
        return summary
