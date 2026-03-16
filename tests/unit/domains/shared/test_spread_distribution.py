"""Tests for the Elo-extended point spread distribution model."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.shared.glicko2 import _SCALE, Glicko2Rating
from sibyl.domains.shared.spread_distribution import (
    SpreadDistConfig,
    SpreadDistributionModel,
    _normal_cdf,
    _normal_pdf,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_rating(elo: float) -> Glicko2Rating:
    """Create a Glicko2Rating from an Elo-scale value."""
    return Glicko2Rating(mu=(elo - 1500.0) / _SCALE)


# ---------------------------------------------------------------------------
# TestSpreadDistConfig
# ---------------------------------------------------------------------------


class TestSpreadDistConfig:
    def test_defaults(self) -> None:
        cfg = SpreadDistConfig()
        assert cfg.base_std == 13.5
        assert cfg.elo_to_spread_factor == 0.04
        assert cfg.skewness == 0.0
        assert cfg.min_games_for_fit == 100

    def test_custom(self) -> None:
        cfg = SpreadDistConfig(
            base_std=10.0,
            elo_to_spread_factor=0.05,
            skewness=0.3,
            min_games_for_fit=50,
        )
        assert cfg.base_std == 10.0
        assert cfg.elo_to_spread_factor == 0.05
        assert cfg.skewness == 0.3
        assert cfg.min_games_for_fit == 50


# ---------------------------------------------------------------------------
# TestNormalHelpers
# ---------------------------------------------------------------------------


class TestNormalHelpers:
    def test_normal_cdf_at_zero(self) -> None:
        assert _normal_cdf(0.0) == pytest.approx(0.5)

    def test_normal_cdf_symmetry(self) -> None:
        assert _normal_cdf(1.0) + _normal_cdf(-1.0) == pytest.approx(1.0)

    def test_normal_pdf_at_zero(self) -> None:
        expected = 1.0 / math.sqrt(2 * math.pi)
        assert _normal_pdf(0.0) == pytest.approx(expected)

    def test_normal_pdf_symmetry(self) -> None:
        assert _normal_pdf(1.5) == pytest.approx(_normal_pdf(-1.5))


# ---------------------------------------------------------------------------
# TestPredict
# ---------------------------------------------------------------------------


class TestPredict:
    def test_equal_teams_margin_near_zero(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1500.0)
        away = _make_rating(1500.0)
        result = model.predict(home, away)
        assert result.expected_margin == pytest.approx(0.0, abs=1e-10)

    def test_strong_favorite_positive_margin(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1600.0)
        away = _make_rating(1500.0)
        result = model.predict(home, away)
        # 100 Elo * 0.04 = 4.0 expected margin
        assert result.expected_margin == pytest.approx(4.0, abs=0.01)

    def test_away_favorite_negative_margin(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1400.0)
        away = _make_rating(1600.0)
        result = model.predict(home, away)
        # -200 Elo * 0.04 = -8.0
        assert result.expected_margin == pytest.approx(-8.0, abs=0.01)

    def test_with_spread_line(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1600.0)
        away = _make_rating(1500.0)
        # Expected margin = 4.0, spread_line = 3.0 → should cover > 50%
        result = model.predict(home, away, spread_line=3.0)
        assert result.cover_prob > 0.5

    def test_spread_line_equals_margin_gives_50pct(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1600.0)
        away = _make_rating(1500.0)
        result = model.predict(home, away, spread_line=4.0)
        assert result.cover_prob == pytest.approx(0.5, abs=0.01)

    def test_result_has_percentiles(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(1550.0)
        away = _make_rating(1500.0)
        result = model.predict(home, away)
        assert set(result.percentiles.keys()) == {10, 25, 50, 75, 90}

    def test_result_std_matches_config(self) -> None:
        cfg = SpreadDistConfig(base_std=10.0)
        model = SpreadDistributionModel(config=cfg)
        home = _make_rating(1500.0)
        away = _make_rating(1500.0)
        result = model.predict(home, away)
        assert result.std == 10.0


# ---------------------------------------------------------------------------
# TestFitFromHistory
# ---------------------------------------------------------------------------


class TestFitFromHistory:
    def test_fit_recovers_known_factor(self) -> None:
        rng = np.random.RandomState(42)
        n = 2000
        true_factor = 0.035
        true_std = 12.0
        rating_diffs = rng.uniform(-200, 200, n)
        margins = true_factor * rating_diffs + rng.normal(0, true_std, n)

        model = SpreadDistributionModel()
        model.fit_from_history(margins, rating_diffs)

        assert model._fitted_factor == pytest.approx(true_factor, abs=0.005)
        assert model._fitted_std == pytest.approx(true_std, rel=0.1)

    def test_fit_updates_skewness(self) -> None:
        rng = np.random.RandomState(42)
        n = 500
        rating_diffs = rng.uniform(-100, 100, n)
        margins = 0.04 * rating_diffs + rng.normal(0, 13.0, n)

        model = SpreadDistributionModel()
        model.fit_from_history(margins, rating_diffs)

        # Skewness from normal residuals should be near zero
        assert abs(model._fitted_skew) < 1.0

    def test_fit_insufficient_data_raises(self) -> None:
        model = SpreadDistributionModel()
        margins = np.array([1.0, 2.0, 3.0])
        diffs = np.array([25.0, 50.0, 75.0])

        with pytest.raises(ValueError, match="Need >= 100"):
            model.fit_from_history(margins, diffs)

    def test_fit_custom_min_games(self) -> None:
        cfg = SpreadDistConfig(min_games_for_fit=5)
        model = SpreadDistributionModel(config=cfg)

        rng = np.random.RandomState(42)
        n = 10
        diffs = rng.uniform(-100, 100, n)
        margins = 0.04 * diffs + rng.normal(0, 13.0, n)

        # Should not raise with min_games=5 and n=10
        model.fit_from_history(margins, diffs)
        assert model._fitted_factor is not None


# ---------------------------------------------------------------------------
# TestCoverProbability
# ---------------------------------------------------------------------------


class TestCoverProbability:
    def test_favorite_at_home(self) -> None:
        model = SpreadDistributionModel()
        # Expected margin 7, spread_line 0 → big favorite, >50%
        prob = model.cover_probability(7.0, 13.5, 0.0)
        assert prob > 0.5

    def test_coin_flip(self) -> None:
        model = SpreadDistributionModel()
        # Expected margin = spread_line → 50%
        prob = model.cover_probability(3.0, 13.5, 3.0)
        assert prob == pytest.approx(0.5)

    def test_underdog(self) -> None:
        model = SpreadDistributionModel()
        # Expected margin -7, spread_line 0 → underdog, <50%
        prob = model.cover_probability(-7.0, 13.5, 0.0)
        assert prob < 0.5

    def test_symmetry(self) -> None:
        model = SpreadDistributionModel()
        p1 = model.cover_probability(5.0, 13.5, 0.0)
        p2 = model.cover_probability(-5.0, 13.5, 0.0)
        assert p1 + p2 == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestTotalProbability
# ---------------------------------------------------------------------------


class TestTotalProbability:
    def test_over_at_expected(self) -> None:
        model = SpreadDistributionModel()
        prob = model.total_probability(45.0, 10.0, 45.0)
        assert prob == pytest.approx(0.5)

    def test_over_below_expected(self) -> None:
        model = SpreadDistributionModel()
        # Total line below expected → over is likely
        prob = model.total_probability(50.0, 10.0, 45.0)
        assert prob > 0.5

    def test_under_above_expected(self) -> None:
        model = SpreadDistributionModel()
        # Total line above expected → over is unlikely
        prob = model.total_probability(40.0, 10.0, 50.0)
        assert prob < 0.5


# ---------------------------------------------------------------------------
# TestMarginPercentiles
# ---------------------------------------------------------------------------


class TestMarginPercentiles:
    def test_50th_equals_expected(self) -> None:
        model = SpreadDistributionModel()
        pcts = model.margin_percentiles(5.0, 13.5)
        assert pcts[50] == pytest.approx(5.0)

    def test_ordering(self) -> None:
        model = SpreadDistributionModel()
        pcts = model.margin_percentiles(3.0, 13.5)
        assert pcts[10] < pcts[25] < pcts[50] < pcts[75] < pcts[90]

    def test_symmetric_around_mean(self) -> None:
        model = SpreadDistributionModel()
        pcts = model.margin_percentiles(0.0, 13.5)
        assert pcts[25] == pytest.approx(-pcts[75])
        assert pcts[10] == pytest.approx(-pcts[90])

    def test_wider_std_wider_spread(self) -> None:
        model = SpreadDistributionModel()
        narrow = model.margin_percentiles(0.0, 5.0)
        wide = model.margin_percentiles(0.0, 20.0)
        assert abs(wide[90] - wide[10]) > abs(narrow[90] - narrow[10])


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_zero_std_cover(self) -> None:
        model = SpreadDistributionModel()
        # Zero std: deterministic at expected margin
        assert model.cover_probability(5.0, 0.0, 3.0) == 1.0
        assert model.cover_probability(5.0, 0.0, 7.0) == 0.0

    def test_zero_std_total(self) -> None:
        model = SpreadDistributionModel()
        assert model.total_probability(45.0, 0.0, 40.0) == 1.0
        assert model.total_probability(45.0, 0.0, 50.0) == 0.0

    def test_extreme_ratings(self) -> None:
        model = SpreadDistributionModel()
        home = _make_rating(2000.0)
        away = _make_rating(1000.0)
        result = model.predict(home, away, spread_line=0.0)
        # 1000 Elo * 0.04 = 40 points expected margin
        assert result.expected_margin == pytest.approx(40.0, abs=0.01)
        # Cover 0 spread should be very likely
        assert result.cover_prob > 0.99

    def test_spread_line_at_expected_gives_50pct(self) -> None:
        model = SpreadDistributionModel()
        prob = model.cover_probability(7.0, 13.5, 7.0)
        assert prob == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# TestFittedVsDefault
# ---------------------------------------------------------------------------


class TestFittedVsDefault:
    def test_predict_uses_fitted_params(self) -> None:
        rng = np.random.RandomState(42)
        n = 200
        true_factor = 0.06
        true_std = 10.0
        rating_diffs = rng.uniform(-200, 200, n)
        margins = true_factor * rating_diffs + rng.normal(0, true_std, n)

        model = SpreadDistributionModel()
        # Before fit: uses config defaults
        home = _make_rating(1600.0)
        away = _make_rating(1500.0)
        result_default = model.predict(home, away)
        assert result_default.expected_margin == pytest.approx(4.0, abs=0.01)
        assert result_default.std == 13.5

        # After fit: uses fitted params
        model.fit_from_history(margins, rating_diffs)
        result_fitted = model.predict(home, away)
        # 100 Elo * ~0.06 = ~6.0 (fitted factor)
        assert result_fitted.expected_margin == pytest.approx(6.0, abs=0.5)
        assert result_fitted.std == pytest.approx(true_std, rel=0.15)
        assert result_fitted.std != 13.5  # should differ from default

    def test_fitted_factor_changes_cover_prob(self) -> None:
        rng = np.random.RandomState(42)
        n = 200
        rating_diffs = rng.uniform(-200, 200, n)
        margins = 0.06 * rating_diffs + rng.normal(0, 10.0, n)

        model = SpreadDistributionModel()
        home = _make_rating(1600.0)
        away = _make_rating(1500.0)

        cover_before = model.predict(home, away, spread_line=5.0).cover_prob
        model.fit_from_history(margins, rating_diffs)
        cover_after = model.predict(home, away, spread_line=5.0).cover_prob

        # Fitted factor is higher → higher expected margin → higher cover prob
        assert cover_after > cover_before
