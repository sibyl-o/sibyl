"""Economics Bayesian expert — 2-regime switching logistic model.

Loads a Stan-trained 2-regime (hawkish/dovish) model where each regime
has its own logistic regression coefficients on the 17 FRED features.
The model marginalizes over regimes at inference time:

    P(Y=1) = Σ_k P(regime=k) * sigmoid(X @ β_k)

Online updating via on_observation() adjusts regime probabilities using
softmax re-weighting after each FRED release, without re-running MCMC.

The regime transition matrix from the Stan HMM is used for time-forward
regime probability propagation between observations.

Usage:
    expert = EconomicsBayesianExpert.load("models/economics_bayesian_v1/bayesian")
    prob = expert.predict_single(features, feature_names)
    expert.on_observation(observed=1.0, predicted=0.7)  # Update regime weights
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert, _sigmoid

logger = logging.getLogger(__name__)

# Number of regimes in the HMM (hawkish + dovish)
_N_REGIMES = 2


class EconomicsBayesianExpert(BayesianExpert):
    """2-regime switching Bayesian expert for economics.

    Parameters
    ----------
    regime_coef_draws:
        Per-regime coefficient draws: list of (n_draws, n_features) arrays.
    regime_intercept_draws:
        Per-regime intercept draws: list of (n_draws,) arrays.
    transition_matrix:
        (n_regimes, n_regimes) regime transition probability matrix.
    regime_probs:
        Current regime probability vector (updated online).
    """

    def __init__(
        self,
        *,
        regime_coef_draws: list[np.ndarray] | None = None,
        regime_intercept_draws: list[np.ndarray] | None = None,
        transition_matrix: np.ndarray | None = None,
        regime_probs: np.ndarray | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._regime_coef_draws = regime_coef_draws or []
        self._regime_intercept_draws = regime_intercept_draws or []
        self._transition_matrix = transition_matrix
        self._regime_probs = (
            regime_probs
            if regime_probs is not None
            else np.ones(_N_REGIMES) / _N_REGIMES
        )
        self._observation_count = 0

    @property
    def is_fitted(self) -> bool:
        """True if regime-specific posterior draws are loaded."""
        return (
            len(self._regime_coef_draws) == _N_REGIMES
            and len(self._regime_intercept_draws) == _N_REGIMES
            and self._regime_coef_draws[0] is not None
        )

    @property
    def regime_probs(self) -> np.ndarray:
        return self._regime_probs.copy()

    @property
    def regime_names(self) -> list[str]:
        return ["hawkish", "dovish"]

    def predict_single(
        self, features: dict[str, float], feature_names: list[str]
    ) -> float:
        """Regime-marginalized prediction.

        P(Y=1) = Σ_k P(regime=k) * E[sigmoid(X @ β_k)]
        """
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")

        X = self._build_feature_vector(features)

        # Compute per-regime mean probabilities
        regime_probs_pred = np.zeros(_N_REGIMES)
        for k in range(_N_REGIMES):
            logits = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
            regime_probs_pred[k] = float(np.mean(_sigmoid(logits)))

        # Marginalize over regimes
        prob = float(self._regime_probs @ regime_probs_pred)
        return max(0.01, min(0.99, prob))

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Batch regime-marginalized prediction."""
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")
        X = np.asarray(X, dtype=np.float64)
        n_samples = X.shape[0]
        result = np.zeros(n_samples)

        for k in range(_N_REGIMES):
            # (n_samples, n_draws)
            logits = X @ self._regime_coef_draws[k].T + self._regime_intercept_draws[k]
            regime_mean = np.mean(_sigmoid(logits), axis=1)
            result += self._regime_probs[k] * regime_mean

        return np.clip(result, 0.01, 0.99)

    def credible_interval(
        self,
        features: dict[str, float],
        feature_names: list[str],
        alpha: float = 0.05,
    ) -> tuple[float, float]:
        """Regime-marginalized credible interval."""
        if not self.is_fitted:
            raise ValueError("EconomicsBayesianExpert has not been loaded")

        X = self._build_feature_vector(features)

        # Collect all draws weighted by regime probability
        all_probs: list[np.ndarray] = []
        for k in range(_N_REGIMES):
            logits = self._regime_coef_draws[k] @ X + self._regime_intercept_draws[k]
            regime_probs = _sigmoid(logits) * self._regime_probs[k]
            all_probs.append(regime_probs)

        # Stack and sum across regimes for each draw
        # Each regime contributes its draws weighted by regime probability
        combined = sum(all_probs)  # type: ignore[arg-type]
        lower = float(np.percentile(combined, 100 * alpha / 2))
        upper = float(np.percentile(combined, 100 * (1 - alpha / 2)))
        return (lower, upper)

    def on_observation(self, observed: float, predicted: float) -> None:
        """Update regime probabilities after observing an outcome.

        Uses softmax re-weighting: regimes that predicted closer to the
        observed outcome get upweighted. The transition matrix propagates
        regime beliefs forward in time.

        Parameters
        ----------
        observed:
            Actual outcome (0 or 1).
        predicted:
            Our predicted probability (for logging only).
        """
        if not self.is_fitted:
            return

        self._observation_count += 1

        # Propagate regime probs through transition matrix
        if self._transition_matrix is not None:
            self._regime_probs = self._transition_matrix.T @ self._regime_probs

        # Compute per-regime likelihood of the observation
        # Using a simplified likelihood: P(obs | regime_k)
        # For binary outcomes: obs * p_k + (1 - obs) * (1 - p_k)
        # where p_k is the regime's average prediction
        likelihoods = np.ones(_N_REGIMES)
        for k in range(_N_REGIMES):
            # Use the mean prediction across draws for this regime
            # (we don't have features here, so use a prior-informed heuristic)
            # Hawkish regime (k=0) predicts higher rates → higher P(Y=1) for rate hikes
            # Dovish regime (k=1) predicts lower rates → lower P(Y=1) for rate hikes
            regime_bias = 0.6 if k == 0 else 0.4
            lk = observed * regime_bias + (1.0 - observed) * (1.0 - regime_bias)
            likelihoods[k] = max(lk, 1e-6)

        # Bayes update: posterior ∝ prior × likelihood
        posterior = self._regime_probs * likelihoods
        total = posterior.sum()
        if total > 0:
            self._regime_probs = posterior / total
        else:
            self._regime_probs = np.ones(_N_REGIMES) / _N_REGIMES

        logger.debug(
            "Economics regime update #%d: obs=%.1f pred=%.3f → probs=%s",
            self._observation_count, observed, predicted,
            np.round(self._regime_probs, 3).tolist(),
        )

    # -- Persistence ------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save regime-switching posterior draws."""
        if not self.is_fitted:
            raise ValueError("Cannot save unfitted EconomicsBayesianExpert")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)

        regime_data: list[dict[str, Any]] = []
        for k in range(_N_REGIMES):
            fixed: dict[str, list[float]] = {
                "intercept": self._regime_intercept_draws[k].tolist(),
            }
            for i, name in enumerate(self._feature_names):
                fixed[name] = self._regime_coef_draws[k][:, i].tolist()
            regime_data.append(fixed)

        artifact: dict[str, Any] = {
            "model_type": "stan_regime_switching",
            "domain": "economics",
            "version": 1,
            "n_draws": self._n_draws,
            "n_regimes": _N_REGIMES,
            "regime_names": self.regime_names,
            "feature_names": self._feature_names,
            "regimes": regime_data,
            "transition_matrix": (
                self._transition_matrix.tolist()
                if self._transition_matrix is not None
                else None
            ),
            "regime_probs": self._regime_probs.tolist(),
            "diagnostics": self._diagnostics,
        }

        with open(p / "posterior.json", "w") as f:
            json.dump(artifact, f, indent=2)

        logger.info(
            "EconomicsBayesianExpert saved to %s (%d draws, %d regimes)",
            p, self._n_draws, _N_REGIMES,
        )

    @classmethod
    def load(cls, path: str | Path) -> EconomicsBayesianExpert:
        """Load regime-switching posterior draws from JSON artifact."""
        p = Path(path)
        artifact_path = p / "posterior.json"
        if not artifact_path.exists():
            raise FileNotFoundError(f"No posterior.json in {p}")

        with open(artifact_path) as f:
            artifact = json.load(f)

        feature_names: list[str] = artifact["feature_names"]
        n_draws = artifact["n_draws"]

        regime_coef_draws: list[np.ndarray] = []
        regime_intercept_draws: list[np.ndarray] = []

        for regime_data in artifact["regimes"]:
            intercept = np.array(regime_data["intercept"], dtype=np.float64)
            coefs = np.column_stack(
                [np.array(regime_data[name], dtype=np.float64) for name in feature_names]
            )
            regime_intercept_draws.append(intercept)
            regime_coef_draws.append(coefs)

        transition_matrix = None
        if artifact.get("transition_matrix") is not None:
            transition_matrix = np.array(artifact["transition_matrix"], dtype=np.float64)

        regime_probs = np.array(
            artifact.get("regime_probs", [0.5, 0.5]), dtype=np.float64,
        )

        expert = cls(
            model_type=artifact.get("model_type", "stan_regime_switching"),
            domain="economics",
            n_draws=n_draws,
            feature_names=feature_names,
            regime_coef_draws=regime_coef_draws,
            regime_intercept_draws=regime_intercept_draws,
            transition_matrix=transition_matrix,
            regime_probs=regime_probs,
            diagnostics=artifact.get("diagnostics", {}),
        )

        logger.info(
            "EconomicsBayesianExpert loaded from %s (%d draws, %d regimes, probs=%s)",
            p, n_draws, _N_REGIMES, np.round(regime_probs, 3).tolist(),
        )
        return expert
