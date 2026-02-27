"""Crypto Bayesian expert -- logistic regression on Boruta-selected features.

Unlike sports models (NFL, MLB, NHL), crypto has no team-level random effects.
The value add is posterior uncertainty quantification:
    - Credible intervals for Kelly sizing confidence scaling
    - Full posterior predictive distribution via base class

The model is a standard logistic regression trained in R via brms/cmdstanr
on the Boruta-selected feature subset. No hierarchical structure is needed
because crypto contracts have no "teams" or group-level entities -- all
variation is captured by the fixed-effect features (momentum, volatility,
macro, on-chain, etc.).

Usage:
    expert = CryptoBayesianExpert.load("models/crypto_v13/bayesian")
    prob = expert.predict_single(features, feature_names)
    prob, ci_width = expert.predict_with_uncertainty(features, feature_names)
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.learning.bayesian_expert import BayesianExpert

logger = logging.getLogger(__name__)


class CryptoBayesianExpert(BayesianExpert):
    """Bayesian logistic regression for crypto binary contracts.

    Unlike sports models, crypto has no team-level random effects.
    The value add is posterior uncertainty quantification:
    - Credible intervals for Kelly sizing confidence scaling
    - Full posterior predictive distribution

    The ``predict_with_uncertainty()`` method returns both the point
    probability and the credible interval width, which downstream
    consumers (UncertaintyDecomposer, Kelly sizer) use to scale
    position sizes inversely with posterior uncertainty.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not self._domain:
            self._domain = "crypto"
        if not self._model_type:
            self._model_type = "brms_logistic"

    def predict_with_uncertainty(
        self,
        features: dict[str, float],
        feature_names: list[str],
        alpha: float = 0.05,
    ) -> tuple[float, float]:
        """Return (probability, ci_width) for Kelly scaling.

        Parameters
        ----------
        features:
            Feature name -> value mapping for this observation.
        feature_names:
            Ordered feature names (may be a superset of model features).
        alpha:
            Significance level (default 0.05 -> 95% credible interval).

        Returns
        -------
        (probability, ci_width) where ci_width = upper - lower bound
        of the posterior predictive credible interval. Narrower intervals
        indicate higher posterior certainty and justify larger Kelly fractions.
        """
        prob = self.predict_single(features, feature_names)
        lo, hi = self.credible_interval(features, feature_names, alpha)
        return prob, hi - lo
