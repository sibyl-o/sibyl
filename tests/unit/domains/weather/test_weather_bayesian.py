"""Tests for Weather Bayesian expert and model integration."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_weather_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with weather-domain synthetic draws.

    Uses the base class directly since WeatherBayesianExpert may not
    exist yet — tests the pattern that weather would use.
    """
    rng = np.random.default_rng(seed)

    feature_names = ["forecast_temp", "day_of_year", "hour"]
    n_features = len(feature_names)

    return BayesianExpert(
        model_type="brms_hierarchical_bias",
        domain="weather",
        n_draws=n_draws,
        feature_names=feature_names,
        intercept_draws=rng.normal(0, 0.3, size=n_draws),
        coef_draws=rng.normal(0, 0.5, size=(n_draws, n_features)),
        random_effects={
            "city": {
                "CHI": rng.normal(-0.5, 0.2, size=n_draws),
                "NYC": rng.normal(0.3, 0.2, size=n_draws),
                "SFO": rng.normal(0.1, 0.3, size=n_draws),
            },
            "season": {
                "winter": rng.normal(-0.2, 0.1, size=n_draws),
                "summer": rng.normal(0.2, 0.1, size=n_draws),
            },
        },
        diagnostics={"rhat_max": 1.01, "ess_bulk_min": 500},
    )


# ---------------------------------------------------------------------------
# Tests: Weather-specific Bayesian patterns
# ---------------------------------------------------------------------------


class TestWeatherBayesianPredict:
    def test_predict_returns_probability(self):
        expert = _make_weather_expert()
        features = {"forecast_temp": 45.0, "day_of_year": 30.0, "hour": 12.0}
        prob = expert.predict_single(features, expert.feature_names)
        assert 0.0 <= prob <= 1.0

    def test_predict_different_features_give_different_probs(self):
        expert = _make_weather_expert()
        p1 = expert.predict_single(
            {"forecast_temp": 20.0, "day_of_year": 30.0, "hour": 12.0},
            expert.feature_names,
        )
        p2 = expert.predict_single(
            {"forecast_temp": 80.0, "day_of_year": 200.0, "hour": 12.0},
            expert.feature_names,
        )
        assert p1 != p2


class TestWeatherRandomEffects:
    def test_random_effects_loaded(self):
        expert = _make_weather_expert()
        assert "city" in expert.random_effects
        assert "CHI" in expert.random_effects["city"]
        assert "season" in expert.random_effects
        assert "winter" in expert.random_effects["season"]

    def test_city_effects_different(self):
        expert = _make_weather_expert()
        chi_mean = np.mean(expert.random_effects["city"]["CHI"])
        nyc_mean = np.mean(expert.random_effects["city"]["NYC"])
        assert chi_mean != nyc_mean


class TestWeatherPersistence:
    def test_save_load_with_random_effects(self, tmp_path: Path):
        expert = _make_weather_expert(n_draws=30)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert "city" in loaded.random_effects
        assert len(loaded.random_effects["city"]) == 3
        assert "season" in loaded.random_effects

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_weather_expert()
        features = {"forecast_temp": 55.0, "day_of_year": 100.0, "hour": 14.0}
        p_before = expert.predict_single(features, expert.feature_names)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, loaded.feature_names)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)


class TestWeatherCredibleInterval:
    def test_interval_bounds(self):
        expert = _make_weather_expert()
        features = {"forecast_temp": 45.0, "day_of_year": 30.0, "hour": 12.0}
        lo, hi = expert.credible_interval(features, expert.feature_names)
        assert 0.0 <= lo <= hi <= 1.0


class TestWeatherConjugateUpdate:
    """Tests for the conjugate normal-normal update pattern.

    These test the mathematical pattern even if the domain-specific
    subclass isn't loaded — we verify the update formula directly.
    """

    def test_normal_normal_posterior_mean(self):
        """Verify conjugate normal-normal update formula."""
        # Prior: N(mu_0, sigma_0^2)
        mu_0 = 2.0
        sigma_0_sq = 1.0

        # Observation: x ~ N(bias_mean, sigma_obs^2)
        x_bar = 3.0
        sigma_obs_sq = 0.5
        n = 1

        # Posterior mean
        precision_0 = 1.0 / sigma_0_sq
        precision_obs = n / sigma_obs_sq
        mu_n = (precision_0 * mu_0 + precision_obs * x_bar) / (precision_0 + precision_obs)

        # Posterior should be between prior and observation
        assert mu_0 < mu_n < x_bar

        # More observations should pull posterior toward data
        n2 = 10
        precision_obs2 = n2 / sigma_obs_sq
        mu_n2 = (precision_0 * mu_0 + precision_obs2 * x_bar) / (precision_0 + precision_obs2)
        assert abs(mu_n2 - x_bar) < abs(mu_n - x_bar)

    def test_normal_normal_posterior_precision_increases(self):
        """Posterior precision should increase with more observations."""
        sigma_0_sq = 1.0
        sigma_obs_sq = 0.5

        precision_0 = 1.0 / sigma_0_sq
        precision_1 = precision_0 + 1 / sigma_obs_sq
        precision_10 = precision_0 + 10 / sigma_obs_sq

        assert precision_1 > precision_0
        assert precision_10 > precision_1
