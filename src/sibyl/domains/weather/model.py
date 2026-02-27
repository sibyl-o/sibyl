"""Weather prediction model — calibrated ensemble forecast.

No ML model needed. This is fundamentally a statistical forecast problem:
    1. Fetch GFS forecast via Open-Meteo for (city, date)
    2. Apply per-city bias correction (historical residuals)
    3. Model temperature as N(μ_corrected, σ_city)
    4. Compute P(temp > threshold) or P(temp < threshold) using math.erfc

The key edge comes from bias correction: GFS has systematic per-city,
per-season biases that the raw market doesn't account for.

Usage:
    model = WeatherPredictionModel()
    prob = model.predict("KXHIGH-26JAN15-CHI-T35", metadata)
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.domains.weather.data.bias_correction import BiasCorrector

logger = logging.getLogger(__name__)

# Unreliable cities: marine layer, mountain effects cause
# GFS forecast errors larger than typical bias correction can handle.
DEFAULT_UNRELIABLE_CITIES: set[str] = {"SFO"}  # Marine layer


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc (no scipy).

    Matches the pattern used in crypto/model.py and other domains.
    """
    return 0.5 * math.erfc(-x / math.sqrt(2))


class WeatherPredictionModel(PredictionModel):
    """Probability model for weather binary contracts.

    Computes P(temp > threshold) or P(temp < threshold) from
    bias-corrected GFS forecasts, assuming normally distributed
    forecast errors.
    """

    def __init__(
        self,
        *,
        bias_corrector: BiasCorrector | None = None,
        model_dir: str = "",
        skip_same_day: bool = True,
        max_forecast_disagreement_f: float = 5.0,
        unreliable_cities: set[str] | None = None,
        min_model_confidence: float = 0.15,
    ) -> None:
        self._bias = bias_corrector or BiasCorrector()
        self._model_dir = model_dir
        self._skip_same_day = skip_same_day
        self._max_disagreement = max_forecast_disagreement_f
        self._unreliable = unreliable_cities or DEFAULT_UNRELIABLE_CITIES
        self._min_confidence = min_model_confidence
        self._bayesian_expert: Any = None

        # Try to load saved bias corrections
        if model_dir:
            bias_path = Path(model_dir) / "bias_corrections.json"
            self._bias.load(bias_path)
            self._load_bayesian_expert()

    def _load_bayesian_expert(self) -> None:
        """Load Bayesian expert from model_dir/bayesian/ if available."""
        if not self._model_dir:
            return
        bayesian_dir = Path(self._model_dir) / "bayesian"
        if not (bayesian_dir / "posterior.json").exists():
            return
        try:
            from sibyl.domains.weather.bayesian_expert import (
                WeatherBayesianExpert,
            )

            self._bayesian_expert = WeatherBayesianExpert.load(bayesian_dir)
            logger.info("Loaded weather Bayesian expert from %s", bayesian_dir)
        except Exception:
            logger.warning("Failed to load weather Bayesian expert", exc_info=True)

    def predict(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> float:
        """Produce probability estimate for a weather contract."""
        result = self.predict_full(contract_id, metadata, **context)
        return float(result["probability"])

    def predict_full(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> dict[str, Any]:
        """Produce full prediction with confidence and details.

        Context may include:
            forecast_high_f: Pre-fetched GFS forecast high
            forecast_low_f: Pre-fetched GFS forecast low
            forecast_date: Date the forecast was issued

        Returns dict with:
            probability: float (0-1)
            confidence: float (0-1)
            corrected_temp: float (bias-corrected forecast)
            sigma: float (forecast uncertainty)
            model_type: "weather_gfs_bias_corrected"
        """
        city = metadata.extra.get("city", "")
        target_date = metadata.extra.get("target_date", "")
        threshold = metadata.extra.get("threshold")
        contract_type = metadata.contract_type

        # Validate inputs
        if threshold is None or not city or not target_date:
            return self._no_prediction("missing_metadata")

        # Unreliable city filter
        if city.upper() in self._unreliable:
            return self._no_prediction("unreliable_city")

        # Get forecast temperature
        if contract_type in ("daily_high", "snowfall"):
            forecast_temp = context.get("forecast_high_f")
        elif contract_type == "daily_low":
            forecast_temp = context.get("forecast_low_f")
        else:
            return self._no_prediction("unknown_contract_type")

        # For snowfall, we'd need a separate model — return low confidence
        if contract_type == "snowfall":
            return self._no_prediction("snowfall_not_supported")

        if forecast_temp is None:
            return self._no_prediction("no_forecast_data")

        # Apply bias correction
        corrected_temp, sigma = self._bias.correct(
            city, forecast_temp, target_date=target_date,
        )

        if sigma <= 0:
            sigma = 3.5  # Fallback

        # Compute probability
        # daily_high: P(actual_high > threshold)
        # daily_low: P(actual_low < threshold)
        if contract_type == "daily_high":
            # YES = high temp will be above threshold
            z = (float(threshold) - corrected_temp) / sigma
            probability = 1.0 - _normal_cdf(z)  # P(X > threshold)
        elif contract_type == "daily_low":
            # YES = low temp will be below threshold
            z = (float(threshold) - corrected_temp) / sigma
            probability = _normal_cdf(z)  # P(X < threshold)
        else:
            return self._no_prediction("unsupported_type")

        # Blend with Bayesian expert if available
        bayesian_prob = None
        model_type = "weather_gfs_bias_corrected"
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            try:
                bay_features = {
                    "forecast_temp": float(forecast_temp),
                    "city": city,
                    "season": (
                        "summer"
                        if 5 <= int(str(target_date).split("-")[1]) <= 9
                        else "winter"
                    ),
                }
                self._bayesian_expert.city = city
                self._bayesian_expert.season = bay_features["season"]
                bayesian_prob = self._bayesian_expert.predict_single(
                    bay_features, self._bayesian_expert.feature_names,
                )
                probability = 0.5 * probability + 0.5 * bayesian_prob
                model_type = "weather_gfs+bayesian"
            except Exception:
                logger.warning("Weather Bayesian prediction failed", exc_info=True)

        # Clamp to valid range
        probability = max(0.01, min(0.99, probability))

        # Confidence scales with:
        # 1. Forecast horizon (implicit in sigma)
        # 2. Distance from 50/50 (extreme predictions = more confident)
        # 3. Number of bias observations
        city_bias = self._bias._biases.get(city.upper(), {})
        season_bias = city_bias.get(
            "summer" if 5 <= int(target_date.split("-")[1]) <= 9 else "winter",
        )
        n_obs = season_bias.n_observations if season_bias else 0

        confidence = self._compute_confidence(probability, sigma, n_obs)

        result: dict[str, Any] = {
            "probability": probability,
            "confidence": confidence,
            "corrected_temp": corrected_temp,
            "raw_forecast": forecast_temp,
            "sigma": sigma,
            "threshold": threshold,
            "city": city,
            "contract_type": contract_type,
            "bias_n_observations": n_obs,
            "model_type": model_type,
        }
        if bayesian_prob is not None:
            result["bayesian_prob"] = bayesian_prob
        return result

    @staticmethod
    def _compute_confidence(
        probability: float, sigma: float, n_obs: int,
    ) -> float:
        """Compute model confidence from prediction characteristics.

        Higher confidence when:
        - Probability is far from 0.5 (clearer signal)
        - Sigma is small (precise forecast)
        - Many bias observations (well-calibrated correction)
        """
        # Distance from 50/50
        signal_strength = abs(probability - 0.5) * 2  # 0 to 1

        # Precision factor: lower sigma → higher confidence
        precision = max(0.0, 1.0 - sigma / 10.0)

        # Observation factor: more obs → higher confidence
        obs_factor = min(1.0, n_obs / 100.0) if n_obs > 0 else 0.3

        confidence = signal_strength * 0.4 + precision * 0.3 + obs_factor * 0.3
        return max(0.0, min(1.0, confidence))

    @staticmethod
    def _no_prediction(reason: str) -> dict[str, Any]:
        """Return a neutral prediction when we can't make a forecast."""
        return {
            "probability": 0.5,
            "confidence": 0.0,
            "model_type": "weather_no_prediction",
            "skip_reason": reason,
        }
