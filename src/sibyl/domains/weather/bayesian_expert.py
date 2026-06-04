"""Weather Bayesian expert -- hierarchical bias model with conjugate updating.

Architecture:
    Training happens offline in R (brms/cmdstanr). The R script fits a
    hierarchical model on GFS forecast residuals:

        bias ~ forecast_temp + (1|city) + (1|season) + (1|city:season)

    Posterior draws are exported as a JSON artifact. This class loads them
    and provides:

    1. Logistic prediction that adds city and season random effects from
       the hierarchical posterior.
    2. Online conjugate normal-normal updating of per-(city, season) bias
       posterior parameters after each new observation.

Conjugate updating:
    Prior:      bias_mean ~ N(mu_0, sigma_0^2)
    Likelihood: residual  ~ N(bias_mean, sigma_obs^2)
    Posterior:  bias_mean | data ~ N(mu_n, sigma_n^2)

    Where:
        precision_0 = 1 / sigma_0^2
        precision_obs = 1 / sigma_obs^2
        mu_n = (precision_0 * mu_0 + n * precision_obs * x_bar) /
               (precision_0 + n * precision_obs)
        precision_n = precision_0 + n * precision_obs

    This gives a principled way to incorporate new forecast-vs-actual
    observations without re-running the full MCMC.

Usage:
    expert = WeatherBayesianExpert.load("models/weather_bayesian_v1/bayesian")
    prob = expert.predict_single(features, feature_names)
    expert.on_observation(observed=42.0, predicted=38.0)  # Update bias
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert, _sigmoid

logger = logging.getLogger(__name__)

# Default observation noise (std in Fahrenheit) for the conjugate update.
# Represents intrinsic day-to-day variability in GFS residuals.
_DEFAULT_SIGMA_OBS: float = 3.5

# Default prior precision (1 / sigma_0^2).  A weakly informative prior
# with sigma_0 = 10 F, so precision_0 = 0.01.
_DEFAULT_PRIOR_PRECISION: float = 0.01


class WeatherBayesianExpert(BayesianExpert):
    """Hierarchical Bayesian expert for weather temperature forecasts.

    Adds per-(city, season) random effects from the brms posterior and
    maintains online-updated bias posterior parameters via conjugate
    normal-normal updating.

    Parameters
    ----------
    city:
        Current city code for online updating (e.g. "CHI").
    season:
        Current season for online updating ("summer" or "winter").
    bias_posteriors:
        Nested dict of online-updated bias parameters:
        {city: {season: {"mu": float, "precision": float, "n": int}}}.
    sigma_obs:
        Observation noise standard deviation for the conjugate update.
    """

    # Artifact directory this expert was loaded from (set by ``load``), so online
    # updates can persist evolved bias posteriors back. Read via ``model_dir``.
    _loaded_from: Path | None = None

    def __init__(
        self,
        *,
        city: str = "",
        season: str = "",
        bias_posteriors: dict[str, dict[str, dict[str, float]]] | None = None,
        sigma_obs: float = _DEFAULT_SIGMA_OBS,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._city = city.upper() if city else ""
        self._season = season.lower() if season else ""
        self._bias_posteriors: dict[str, dict[str, dict[str, float]]] = bias_posteriors or {}
        self._sigma_obs = sigma_obs
        self._observation_count = 0

    # -- Properties ---------------------------------------------------------

    @property
    def city(self) -> str:
        return self._city

    @city.setter
    def city(self, value: str) -> None:
        self._city = value.upper() if value else ""

    @property
    def season(self) -> str:
        return self._season

    @season.setter
    def season(self, value: str) -> None:
        self._season = value.lower() if value else ""

    @property
    def model_dir(self) -> Path | None:
        """Directory this expert was loaded from, or None if built in-memory.

        Used by the online-update subscriber to persist the evolved
        (city, season) bias posteriors back to the same artifact.
        """
        return getattr(self, "_loaded_from", None)

    @property
    def bias_mean(self) -> float:
        """Current posterior mean for the active city/season bias."""
        entry = self._get_bias_entry(self._city, self._season)
        return entry["mu"]

    @property
    def bias_precision(self) -> float:
        """Current posterior precision for the active city/season bias."""
        entry = self._get_bias_entry(self._city, self._season)
        return entry["precision"]

    # -- Prediction ---------------------------------------------------------

    def _compute_logits(
        self, X: np.ndarray, features: dict[str, float] | None = None
    ) -> np.ndarray:
        """Compute logits with city and season random effects.

        The base logits are intercept + X @ coef_draws.  On top of that
        we add random effect draws for the current city, season, and the
        city:season interaction from the artifact.

        Returns 1-D array of shape (n_draws,).
        """
        assert self._intercept_draws is not None
        assert self._coef_draws is not None

        logits = self._coef_draws @ X + self._intercept_draws

        # Add city random effect
        city_key = self._city
        if city_key and "city" in self._random_effects:
            city_re = self._random_effects["city"].get(city_key)
            if city_re is not None:
                logits = logits + city_re

        # Add season random effect
        season_key = self._season
        if season_key and "season" in self._random_effects:
            season_re = self._random_effects["season"].get(season_key)
            if season_re is not None:
                logits = logits + season_re

        # Add city:season interaction random effect
        if city_key and season_key and "city:season" in self._random_effects:
            interaction_key = f"{city_key}:{season_key}"
            interaction_re = self._random_effects["city:season"].get(interaction_key)
            if interaction_re is not None:
                logits = logits + interaction_re

        return logits  # type: ignore[no-any-return]

    def predict_single(self, features: dict[str, float], feature_names: list[str]) -> float:
        """Single prediction with random effects and online bias adjustment.

        Sets city/season from features if available, then delegates to
        the base class which calls our overridden _compute_logits.
        """
        if not self.is_fitted:
            raise ValueError("WeatherBayesianExpert has not been loaded")

        # Auto-set city/season from features dict if provided
        if "city" in features:
            self._city = str(features["city"]).upper()
        if "season" in features:
            self._season = str(features["season"]).lower()

        X = self._build_feature_vector(features)
        logits = self._compute_logits(X, features)
        probs = _sigmoid(logits)
        prob = float(np.mean(probs))

        # Apply online bias adjustment from conjugate posterior
        # The bias posterior gives us a correction to the mean prediction.
        entry = self._get_bias_entry(self._city, self._season)
        if entry["n"] > 0:
            # Shift the probability by the posterior bias mean, scaled.
            # A positive bias_mu means forecasts tend to overpredict,
            # so we should reduce the probability slightly.
            # We apply this as a logit-space shift for numerical stability.
            mean_logit = float(np.mean(logits))
            adjusted_logit = mean_logit - entry["mu"] * 0.1
            prob = float(_sigmoid(np.array([adjusted_logit]))[0])

        return max(0.01, min(0.99, prob))

    # -- Online updating ----------------------------------------------------

    def on_observation(self, observed: float, predicted: float) -> None:
        """Conjugate normal-normal update of the city/season bias posterior.

        The residual (observed - predicted) is treated as a noisy
        observation of the true bias for the current (city, season).

        Parameters
        ----------
        observed:
            Actual observed temperature (Fahrenheit).
        predicted:
            Model-predicted / forecast temperature (Fahrenheit).
        """
        if not self._city or not self._season:
            logger.debug(
                "on_observation skipped: city=%r season=%r",
                self._city,
                self._season,
            )
            return

        self._observation_count += 1
        residual = observed - predicted

        entry = self._get_bias_entry(self._city, self._season)
        mu_0 = entry["mu"]
        precision_0 = entry["precision"]
        n = entry["n"]

        # Observation precision
        precision_obs = 1.0 / (self._sigma_obs**2)

        # Running sufficient statistics: we track the posterior directly.
        # Each new observation shifts the posterior incrementally.
        # For a single new observation (n_new = 1):
        #   precision_n = precision_0 + precision_obs
        #   mu_n = (precision_0 * mu_0 + precision_obs * residual) / precision_n
        precision_n = precision_0 + precision_obs
        mu_n = (precision_0 * mu_0 + precision_obs * residual) / precision_n

        # Update the entry
        entry["mu"] = mu_n
        entry["precision"] = precision_n
        entry["n"] = n + 1

        logger.debug(
            "Weather bias update #%d [%s/%s]: residual=%.2f "
            "mu=%.4f->%.4f precision=%.4f->%.4f n=%d",
            self._observation_count,
            self._city,
            self._season,
            residual,
            mu_0,
            mu_n,
            precision_0,
            precision_n,
            n + 1,
        )

    # -- Internal helpers ---------------------------------------------------

    def _get_bias_entry(self, city: str, season: str) -> dict[str, float]:
        """Get or create the bias posterior entry for a city/season pair."""
        if not city:
            city = "_default"
        if not season:
            season = "winter"

        if city not in self._bias_posteriors:
            self._bias_posteriors[city] = {}
        if season not in self._bias_posteriors[city]:
            self._bias_posteriors[city][season] = {
                "mu": 0.0,
                "precision": _DEFAULT_PRIOR_PRECISION,
                "n": 0,
            }
        return self._bias_posteriors[city][season]

    # -- Persistence --------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save posterior draws plus online-updated bias parameters."""
        if not self.is_fitted:
            raise ValueError("Cannot save unfitted WeatherBayesianExpert")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)

        assert self._intercept_draws is not None
        assert self._coef_draws is not None

        # Build fixed effects dict: {name: [draws...]}
        fixed_effects: dict[str, list[float]] = {
            "intercept": self._intercept_draws.tolist(),
        }
        for i, name in enumerate(self._feature_names):
            fixed_effects[name] = self._coef_draws[:, i].tolist()

        # Build random effects dict
        random_effects: dict[str, dict[str, list[float]]] = {}
        for group_var, levels in self._random_effects.items():
            random_effects[group_var] = {level: draws.tolist() for level, draws in levels.items()}

        artifact: dict[str, Any] = {
            "model_type": "brms_hierarchical_bias",
            "domain": "weather",
            "version": 1,
            "n_draws": self._n_draws,
            "feature_names": self._feature_names,
            "fixed_effects": fixed_effects,
            "random_effects": random_effects,
            "diagnostics": self._diagnostics,
            "bias_posteriors": self._bias_posteriors,
            "sigma_obs": self._sigma_obs,
        }

        with open(p / "posterior.json", "w") as f:
            json.dump(artifact, f, indent=2)

        logger.info(
            "WeatherBayesianExpert saved to %s (%d draws, %d features, "
            "%d city/season bias entries)",
            p,
            self._n_draws,
            len(self._feature_names),
            sum(len(s) for s in self._bias_posteriors.values()),
        )

    @classmethod
    def load(cls, path: str | Path) -> WeatherBayesianExpert:
        """Load hierarchical posterior draws and bias posteriors from JSON.

        Parameters
        ----------
        path:
            Directory containing posterior.json.

        Returns
        -------
        Fitted WeatherBayesianExpert instance.
        """
        p = Path(path)
        artifact_path = p / "posterior.json"
        if not artifact_path.exists():
            raise FileNotFoundError(f"No posterior.json in {p}")

        with open(artifact_path) as f:
            artifact = json.load(f)

        feature_names: list[str] = artifact["feature_names"]
        fixed = artifact["fixed_effects"]
        n_draws = artifact["n_draws"]

        intercept_draws = np.array(fixed["intercept"], dtype=np.float64)
        coef_draws = np.column_stack(
            [np.array(fixed[name], dtype=np.float64) for name in feature_names]
        )

        # Load random effects
        random_effects: dict[str, dict[str, np.ndarray]] = {}
        for group_var, levels in artifact.get("random_effects", {}).items():
            random_effects[group_var] = {
                level: np.array(draws, dtype=np.float64) for level, draws in levels.items()
            }

        # Load online-updated bias posteriors
        bias_posteriors: dict[str, dict[str, dict[str, float]]] = artifact.get(
            "bias_posteriors", {}
        )
        sigma_obs = artifact.get("sigma_obs", _DEFAULT_SIGMA_OBS)

        expert = cls(
            model_type=artifact.get("model_type", "brms_hierarchical_bias"),
            domain="weather",
            n_draws=n_draws,
            feature_names=feature_names,
            intercept_draws=intercept_draws,
            coef_draws=coef_draws,
            random_effects=random_effects,
            diagnostics=artifact.get("diagnostics", {}),
            bias_posteriors=bias_posteriors,
            sigma_obs=sigma_obs,
        )
        # Remember the load directory so online bias updates can persist the
        # evolved (city, season) posteriors back to the same artifact.
        expert._loaded_from = p

        logger.info(
            "WeatherBayesianExpert loaded from %s (%d draws, %d features, "
            "%d city/season bias entries)",
            p,
            n_draws,
            len(feature_names),
            sum(len(s) for s in bias_posteriors.values()),
        )
        return expert
