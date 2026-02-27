"""NHL Bayesian expert -- hierarchical logistic model with team + goalie effects.

Extends the base BayesianExpert with 4 group-level random intercepts:

    win ~ (1|home_team) + (1|away_team) + (1|goalie_home) + (1|goalie_away)
          + skater_features

This captures NHL-specific structure where goaltending has the highest
single-player impact in team sports (~0.920 vs ~0.906 save% is massive)
and team-level strength beyond what fixed-effect features capture.

Random effect groups:
    home_team  -- 32 NHL teams (home ice advantage + team strength)
    away_team  -- 32 NHL teams (road performance)
    goalie_home -- ~60 goalies (starter quality, home context)
    goalie_away -- ~60 goalies (starter quality, road context)

The model is trained offline in R via brms (see bayesian/train_nhl.R) and
posterior draws are exported to JSON.  Inference is pure numpy: no R
dependency at runtime.

Usage:
    expert = NHLBayesianExpert.load("models/nhl_v2/bayesian")
    prob = expert.predict_single(bay_features, feature_names)
    lo, hi = expert.credible_interval(bay_features, feature_names)
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert

logger = logging.getLogger(__name__)

# The 4 random-effect groups in the hierarchical model.
_RANDOM_EFFECT_GROUPS = ("home_team", "away_team", "goalie_home", "goalie_away")


class NHLBayesianExpert(BayesianExpert):
    """Hierarchical Bayesian expert for NHL with team + goalie random effects.

    Overrides ``_compute_logits()`` to add random intercepts for the
    home/away team and home/away starting goalie.  The feature dict must
    include private keys ``_home_team``, ``_away_team``, ``_goalie_home``,
    ``_goalie_away`` that map to the group-level identifiers (e.g. "BOS",
    "8478024").

    All persistence (save/load) is handled by the base class, which
    already serializes ``_random_effects`` as part of the JSON artifact.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Validate that random effects cover the expected groups (warn, don't crash).
        for group in _RANDOM_EFFECT_GROUPS:
            if group not in self._random_effects:
                logger.debug(
                    "NHL Bayesian expert missing random-effect group '%s' "
                    "(will use zero offset for unseen levels)",
                    group,
                )

    def _compute_logits(
        self, X: np.ndarray, features: dict[str, float] | None = None
    ) -> np.ndarray:
        """Compute logits with team and goalie random intercepts.

        Base logits (intercept + fixed effects) are computed by the parent,
        then we add the posterior draws for each matched random-effect group.

        Parameters
        ----------
        X:
            1-D feature vector (n_features,).
        features:
            Feature dict including ``_home_team``, ``_away_team``,
            ``_goalie_home``, ``_goalie_away`` private keys.

        Returns
        -------
        1-D array of logits (n_draws,).
        """
        logits = super()._compute_logits(X, features)

        if features is None:
            return logits

        for group in _RANDOM_EFFECT_GROUPS:
            key = features.get(f"_{group}", "")
            if isinstance(key, (int, float)):
                key = str(int(key)) if key == key else ""  # NaN guard
            group_effects = self._random_effects.get(group, {})
            if key and key in group_effects:
                logits = logits + group_effects[key]

        return logits
