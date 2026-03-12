"""MLB Bayesian expert -- hierarchical model with team AND pitcher random effects.

Extends the base BayesianExpert with MLB-specific hierarchical structure:
    win ~ (1|home_team) + (1|away_team) + (1|starter_home) + (1|starter_away)
          + batting_features

This is the largest random effect structure in Sibyl: 30 team intercepts
plus ~200 pitcher intercepts (partial pooling shrinks low-sample pitchers
toward the population mean).  Pitcher identity dominates MLB game outcomes
more than any other single factor, making the hierarchical structure
particularly valuable here.

At inference time, four random effect groups shift the logit:
    1. home_team  -- franchise-level home strength
    2. away_team  -- franchise-level away strength
    3. starter_home -- individual starting pitcher home effect
    4. starter_away -- individual starting pitcher away effect

Uses base class save/load -- the posterior.json artifact stores all four
random effect groups in the standard ``random_effects`` dict.

Usage:
    from sibyl.domains.mlb.bayesian_expert import MLBBayesianExpert

    expert = MLBBayesianExpert.load("models/mlb_v1/bayesian")
    prob = expert.predict_single(
        {"home_ops": 0.750, "away_era": 3.45,
         "_home_team": "NYY", "_away_team": "BOS",
         "_starter_home": "543037", "_starter_away": "605483"},
        feature_names=["home_ops", "away_era"],
    )
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert, _sigmoid  # noqa: F401

logger = logging.getLogger(__name__)

# All 30 MLB teams (used for validation, not required for inference)
MLB_TEAMS = frozenset(
    [
        "ARI",
        "ATL",
        "BAL",
        "BOS",
        "CHC",
        "CHW",
        "CIN",
        "CLE",
        "COL",
        "DET",
        "HOU",
        "KC",
        "LAA",
        "LAD",
        "MIA",
        "MIL",
        "MIN",
        "NYM",
        "NYY",
        "OAK",
        "PHI",
        "PIT",
        "SD",
        "SEA",
        "SF",
        "STL",
        "TB",
        "TEX",
        "TOR",
        "WAS",
    ]
)

# Random effect group names -- must match posterior.json keys and
# the _<group> feature keys passed by the caller.
_RE_GROUPS = ("home_team", "away_team", "starter_home", "starter_away")


class MLBBayesianExpert(BayesianExpert):
    """MLB hierarchical Bayesian expert with team + pitcher random intercepts.

    Extends the base class with four random effect groups that shift the
    logit for each posterior draw.  This captures partial-pooling estimates
    of team strength and pitcher quality from the brms hierarchical model.

    The random effects are stored in ``self._random_effects`` as::

        {"home_team":     {"NYY": array(n_draws,), ...},
         "away_team":     {"NYY": array(n_draws,), ...},
         "starter_home":  {"543037": array(n_draws,), ...},
         "starter_away":  {"543037": array(n_draws,), ...}}

    At inference, the caller passes ``_home_team``, ``_away_team``,
    ``_starter_home``, and ``_starter_away`` keys in the features dict
    to activate the corresponding random effects.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not self._domain:
            self._domain = "mlb"
        if not self._model_type:
            self._model_type = "mlb_hierarchical_brms"

    def _compute_logits(
        self, X: np.ndarray, features: dict[str, float] | None = None
    ) -> np.ndarray:
        """Compute logits with team AND pitcher random effects added.

        Steps:
            1. Base logits from fixed effects: intercept + X @ beta
            2. Add home_team random intercept (if available)
            3. Add away_team random intercept (if available)
            4. Add starter_home random intercept (if available)
            5. Add starter_away random intercept (if available)

        Parameters
        ----------
        X:
            1-D feature vector (n_features,).
        features:
            Full feature dict; must contain ``_home_team``, ``_away_team``,
            ``_starter_home``, and ``_starter_away`` string keys for
            random effect lookup.

        Returns
        -------
        1-D array of logits (n_draws,).
        """
        logits = super()._compute_logits(X, features)

        if features is None:
            return logits

        for group in _RE_GROUPS:
            key = str(features.get(f"_{group}", ""))
            if key and key in self._random_effects.get(group, {}):
                logits = logits + self._random_effects[group][key]

        return logits

    # -- Convenience accessors ---------------------------------------------------

    @property
    def home_teams(self) -> list[str]:
        """Return list of home teams with random effects."""
        return sorted(self._random_effects.get("home_team", {}).keys())

    @property
    def away_teams(self) -> list[str]:
        """Return list of away teams with random effects."""
        return sorted(self._random_effects.get("away_team", {}).keys())

    @property
    def home_pitchers(self) -> list[str]:
        """Return list of home starter IDs with random effects."""
        return sorted(self._random_effects.get("starter_home", {}).keys())

    @property
    def away_pitchers(self) -> list[str]:
        """Return list of away starter IDs with random effects."""
        return sorted(self._random_effects.get("starter_away", {}).keys())

    @property
    def n_random_effects(self) -> dict[str, int]:
        """Count of levels per random effect group."""
        return {group: len(self._random_effects.get(group, {})) for group in _RE_GROUPS}

    def team_strength(self, team: str, group: str = "home_team") -> float | None:
        """Return posterior mean random effect for a team.

        Parameters
        ----------
        team:
            Team abbreviation (e.g. "NYY").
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

    def pitcher_strength(self, pitcher_id: str, group: str = "starter_home") -> float | None:
        """Return posterior mean random effect for a pitcher.

        Parameters
        ----------
        pitcher_id:
            MLBAM player ID as string (e.g. "543037").
        group:
            Which grouping variable ("starter_home" or "starter_away").

        Returns
        -------
        Posterior mean of the random intercept, or None if pitcher not found.
        """
        draws = self._random_effects.get(group, {}).get(pitcher_id)
        if draws is None:
            return None
        return float(np.mean(draws))

    def team_strengths_summary(self) -> dict[str, dict[str, float]]:
        """Return posterior mean random effect for all teams, both groups.

        Returns
        -------
        {"home_team": {"NYY": 0.23, ...}, "away_team": {"NYY": -0.05, ...}}
        """
        summary: dict[str, dict[str, float]] = {}
        for group_var in ("home_team", "away_team"):
            group_data = self._random_effects.get(group_var, {})
            summary[group_var] = {
                team: float(np.mean(draws)) for team, draws in sorted(group_data.items())
            }
        return summary

    def pitcher_strengths_summary(self) -> dict[str, dict[str, float]]:
        """Return posterior mean random effect for all pitchers, both groups.

        Returns
        -------
        {"starter_home": {"543037": 0.15, ...}, "starter_away": {"543037": -0.08, ...}}
        """
        summary: dict[str, dict[str, float]] = {}
        for group_var in ("starter_home", "starter_away"):
            group_data = self._random_effects.get(group_var, {})
            summary[group_var] = {
                pid: float(np.mean(draws)) for pid, draws in sorted(group_data.items())
            }
        return summary

    def top_pitchers(self, group: str = "starter_home", n: int = 10) -> list[tuple[str, float]]:
        """Return top-N pitchers by posterior mean random effect.

        Parameters
        ----------
        group:
            "starter_home" or "starter_away".
        n:
            Number of top pitchers to return.

        Returns
        -------
        List of (pitcher_id, posterior_mean) sorted descending.
        """
        group_data = self._random_effects.get(group, {})
        strengths = [(pid, float(np.mean(draws))) for pid, draws in group_data.items()]
        strengths.sort(key=lambda x: x[1], reverse=True)
        return strengths[:n]
