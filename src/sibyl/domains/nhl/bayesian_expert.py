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
    bay_features = adapt_extractor_features(extractor_features)
    prob = expert.predict_single(bay_features, expert.feature_names)
    lo, hi = expert.credible_interval(bay_features, expert.feature_names)

Feature-name adapter:
    The Bayesian artifact was trained with a different feature naming
    convention than the current NHLFeatureExtractor (e.g.
    ``home_goals_per_game`` vs ``home_gf_per_game``,
    ``home_rest_days`` vs ``rest_days_home``, ``is_home_b2b`` vs
    ``home_back_to_back``). ``adapt_extractor_features`` maps the
    extractor's output to the names the artifact expects, deriving
    composite features (e.g. ``home_goal_diff_per_game``) where needed.
    Without this adapter every Bayesian feature would default to 0.0 and
    the resulting probability would collapse to the intercept-plus-random-
    effects baseline.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert

logger = logging.getLogger(__name__)

# The 4 random-effect groups in the hierarchical model.
_RANDOM_EFFECT_GROUPS = ("home_team", "away_team", "goalie_home", "goalie_away")


# Direct name mappings: bayesian-expected -> extractor-produced.
# Both names refer to the *same* underlying quantity; this is purely a
# rename. Bayesian-expected names that have no rename here are derived
# (see _DERIVED_FEATURES) or fall through as missing (default 0.0).
_DIRECT_NAME_MAP: dict[str, str] = {
    "home_goals_per_game": "home_gf_per_game",
    "away_goals_per_game": "away_gf_per_game",
    "home_goals_against_per_game": "home_ga_per_game",
    "away_goals_against_per_game": "away_ga_per_game",
    "home_save_pct": "home_starter_sv_pct",
    "away_save_pct": "away_starter_sv_pct",
    "home_win_pct": "home_win_pct_season",
    "away_win_pct": "away_win_pct_season",
    "home_recent_form": "home_pythagorean_wpct",
    "away_recent_form": "away_pythagorean_wpct",
    "home_rest_days": "rest_days_home",
    "away_rest_days": "rest_days_away",
    "is_home_b2b": "home_back_to_back",
    "is_away_b2b": "away_back_to_back",
    # These names are identical in both schemas; listed for explicitness:
    "home_pp_pct": "home_pp_pct",
    "away_pp_pct": "away_pp_pct",
    "home_pk_pct": "home_pk_pct",
    "away_pk_pct": "away_pk_pct",
    "home_shots_per_game": "home_shots_per_game",
    "away_shots_per_game": "away_shots_per_game",
    "home_shooting_pct": "home_shooting_pct",
    "away_shooting_pct": "away_shooting_pct",
}


def adapt_extractor_features(features: dict[str, Any]) -> dict[str, float]:
    """Translate NHLFeatureExtractor output to Bayesian-expert feature names.

    Bayesian artifacts trained at an earlier point in the project's
    history use a different naming convention than the current extractor
    (see module docstring). This function builds a fresh dict with the
    artifact's expected keys, deriving composite features where the
    artifact expects something the extractor doesn't emit verbatim.

    Random-effect group keys (``_home_team``, ``_away_team``,
    ``_goalie_home``, ``_goalie_away``) are passed through unchanged.

    Missing source values come through as NaN; downstream
    ``BayesianExpert._build_feature_vector`` substitutes 0.0 for missing
    keys, so callers can pass partial dicts safely.

    Args:
        features: Output of ``NHLFeatureExtractor.extract``.

    Returns:
        New dict with Bayesian-artifact-compatible feature names plus
        the random-effect identifier keys.
    """
    adapted: dict[str, float] = {}

    # 1. Direct renames (and identity passthroughs).
    for bay_name, ext_name in _DIRECT_NAME_MAP.items():
        if ext_name in features and features[ext_name] is not None:
            adapted[bay_name] = float(features[ext_name])

    # 2. Derived: goal differential per game = GF/g - GA/g.
    for prefix in ("home", "away"):
        gf = features.get(f"{prefix}_gf_per_game")
        ga = features.get(f"{prefix}_ga_per_game")
        if gf is not None and ga is not None:
            try:
                adapted[f"{prefix}_goal_diff_per_game"] = float(gf) - float(ga)
            except (TypeError, ValueError):
                pass

    # 3. Pass through random-effect identifier keys.
    for re_key in ("_home_team", "_away_team", "_goalie_home", "_goalie_away"):
        if re_key in features:
            adapted[re_key] = features[re_key]  # type: ignore[assignment]

    return adapted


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
