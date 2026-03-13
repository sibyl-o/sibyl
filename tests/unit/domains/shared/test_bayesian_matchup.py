"""Tests for BayesianMatchupModel with Glicko-2 MC sampling."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.bayesian_matchup import (
    BayesianMatchupModel,
    MatchupConfig,
    MatchupResult,
)
from sibyl.domains.shared.glicko2 import Glicko2Rating

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def model() -> BayesianMatchupModel:
    return BayesianMatchupModel()


@pytest.fixture()
def small_model() -> BayesianMatchupModel:
    """Model with fewer samples for faster tests."""
    return BayesianMatchupModel(MatchupConfig(n_samples=5_000))


@pytest.fixture()
def equal_teams() -> tuple[Glicko2Rating, Glicko2Rating]:
    return Glicko2Rating(), Glicko2Rating()


@pytest.fixture()
def strong_vs_weak() -> tuple[Glicko2Rating, Glicko2Rating]:
    strong = Glicko2Rating(mu=2.0, phi=0.5, sigma=0.06)
    weak = Glicko2Rating(mu=-1.5, phi=0.5, sigma=0.06)
    return strong, weak


# ---------------------------------------------------------------------------
# TestMatchupConfig
# ---------------------------------------------------------------------------


class TestMatchupConfig:
    def test_defaults(self) -> None:
        cfg = MatchupConfig()
        assert cfg.n_samples == 10_000
        assert cfg.home_advantage_elo == 48.0
        assert cfg.upset_bonus == 0.05

    def test_custom_values(self) -> None:
        cfg = MatchupConfig(
            n_samples=50_000, home_advantage_elo=60.0, upset_bonus=0.10
        )
        assert cfg.n_samples == 50_000
        assert cfg.home_advantage_elo == 60.0
        assert cfg.upset_bonus == 0.10

    def test_frozen(self) -> None:
        cfg = MatchupConfig()
        with pytest.raises(AttributeError):
            cfg.n_samples = 999  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestPredict
# ---------------------------------------------------------------------------


class TestPredict:
    def test_equal_teams_near_half(self, model: BayesianMatchupModel) -> None:
        home = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)
        away = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)
        result = model.predict(home, away)
        # Home advantage shifts above 0.5
        assert 0.50 < result.home_win_prob < 0.60
        assert abs(result.home_win_prob + result.away_win_prob - 1.0) < 1e-9

    def test_strong_vs_weak(
        self, model: BayesianMatchupModel, strong_vs_weak: tuple
    ) -> None:
        strong, weak = strong_vs_weak
        result = model.predict(strong, weak)
        assert result.home_win_prob > 0.85

    def test_weak_at_home_vs_strong(
        self, model: BayesianMatchupModel, strong_vs_weak: tuple
    ) -> None:
        strong, weak = strong_vs_weak
        # Weak team at home vs strong away
        result = model.predict(weak, strong)
        assert result.home_win_prob < 0.20

    def test_home_advantage_effect(
        self, small_model: BayesianMatchupModel
    ) -> None:
        r1 = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)
        r2 = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)

        result_home = small_model.predict(r1, r2)

        # Without home advantage
        no_hfa = BayesianMatchupModel(
            MatchupConfig(n_samples=5_000, home_advantage_elo=0.0)
        )
        result_neutral = no_hfa.predict(r1, r2)

        # Home advantage should increase home win prob
        assert result_home.home_win_prob > result_neutral.home_win_prob

    def test_result_ratings_stored(
        self, model: BayesianMatchupModel
    ) -> None:
        home = Glicko2Rating(mu=1.0, phi=0.8)
        away = Glicko2Rating(mu=-0.5, phi=0.6)
        result = model.predict(home, away)
        assert result.home_rating is home
        assert result.away_rating is away

    def test_effective_sample_size(
        self, model: BayesianMatchupModel
    ) -> None:
        home = Glicko2Rating()
        away = Glicko2Rating()
        result = model.predict(home, away)
        assert result.effective_sample_size == 10_000


# ---------------------------------------------------------------------------
# TestSampleWinProb
# ---------------------------------------------------------------------------


class TestSampleWinProb:
    def test_shape(self, model: BayesianMatchupModel) -> None:
        home = Glicko2Rating()
        away = Glicko2Rating()
        samples = model._sample_win_prob(home, away, 1000)
        assert samples.shape == (1000,)

    def test_values_in_range(self, model: BayesianMatchupModel) -> None:
        home = Glicko2Rating(mu=1.5, phi=0.8)
        away = Glicko2Rating(mu=-1.0, phi=0.8)
        samples = model._sample_win_prob(home, away, 5000)
        assert np.all(samples >= 0.0)
        assert np.all(samples <= 1.0)

    def test_home_advantage_shifts_distribution(
        self, small_model: BayesianMatchupModel
    ) -> None:
        r = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)
        samples_hfa = small_model._sample_win_prob(r, r, 5000)

        no_hfa = BayesianMatchupModel(
            MatchupConfig(n_samples=5_000, home_advantage_elo=0.0)
        )
        samples_neutral = no_hfa._sample_win_prob(r, r, 5000)

        assert np.mean(samples_hfa) > np.mean(samples_neutral)


# ---------------------------------------------------------------------------
# TestLogisticWinProb
# ---------------------------------------------------------------------------


class TestLogisticWinProb:
    def test_zero_diff(self, model: BayesianMatchupModel) -> None:
        assert model._logistic_win_prob(0.0) == pytest.approx(0.5)

    def test_large_positive(self, model: BayesianMatchupModel) -> None:
        assert model._logistic_win_prob(5.0) > 0.99

    def test_large_negative(self, model: BayesianMatchupModel) -> None:
        assert model._logistic_win_prob(-5.0) < 0.01

    def test_symmetry(self, model: BayesianMatchupModel) -> None:
        p_pos = model._logistic_win_prob(1.5)
        p_neg = model._logistic_win_prob(-1.5)
        assert p_pos + p_neg == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestBatchPredict
# ---------------------------------------------------------------------------


class TestBatchPredict:
    def test_multiple_matchups(
        self, small_model: BayesianMatchupModel
    ) -> None:
        matchups = [
            (Glicko2Rating(mu=1.0), Glicko2Rating(mu=-1.0)),
            (Glicko2Rating(mu=0.0), Glicko2Rating(mu=0.0)),
            (Glicko2Rating(mu=-0.5), Glicko2Rating(mu=0.5)),
        ]
        results = small_model.batch_predict(matchups)
        assert len(results) == 3
        assert all(isinstance(r, MatchupResult) for r in results)

    def test_empty_batch(self, model: BayesianMatchupModel) -> None:
        results = model.batch_predict([])
        assert results == []


# ---------------------------------------------------------------------------
# TestCalibrationCheck
# ---------------------------------------------------------------------------


class TestCalibrationCheck:
    def test_perfect_predictions(
        self, small_model: BayesianMatchupModel
    ) -> None:
        # Strong home teams always win
        strong = Glicko2Rating(mu=3.0, phi=0.3)
        weak = Glicko2Rating(mu=-2.0, phi=0.3)
        results = [small_model.predict(strong, weak) for _ in range(10)]
        outcomes = [1] * 10  # all home wins
        cal = small_model.calibration_check(results, outcomes)
        assert cal["brier_score"] < 0.05
        assert cal["mean_actual"] == 1.0
        assert cal["n_games"] == 10.0

    def test_random_predictions(
        self, small_model: BayesianMatchupModel
    ) -> None:
        r = Glicko2Rating(mu=0.0, phi=0.5)
        results = [small_model.predict(r, r) for _ in range(20)]
        # Half home wins, half away
        outcomes = [1, 0] * 10
        cal = small_model.calibration_check(results, outcomes)
        assert 0.0 <= cal["brier_score"] <= 1.0
        assert cal["mean_actual"] == pytest.approx(0.5)
        assert cal["n_games"] == 20.0

    def test_length_mismatch_raises(
        self, model: BayesianMatchupModel
    ) -> None:
        r = Glicko2Rating()
        results = [model.predict(r, r)]
        with pytest.raises(ValueError, match="Length mismatch"):
            model.calibration_check(results, [1, 0])

    def test_empty_inputs(self, model: BayesianMatchupModel) -> None:
        cal = model.calibration_check([], [])
        assert cal["brier_score"] == 0.0
        assert cal["n_games"] == 0.0


# ---------------------------------------------------------------------------
# TestUncertainty
# ---------------------------------------------------------------------------


class TestUncertainty:
    def test_high_rd_wider_ci(self, model: BayesianMatchupModel) -> None:
        # High RD → wide CI
        high_rd = Glicko2Rating(mu=0.5, phi=2.0, sigma=0.06)
        low_rd = Glicko2Rating(mu=0.5, phi=0.3, sigma=0.06)
        opponent = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)

        result_high = model.predict(high_rd, opponent)
        result_low = model.predict(low_rd, opponent)

        ci_width_high = (
            result_high.confidence_interval[1]
            - result_high.confidence_interval[0]
        )
        ci_width_low = (
            result_low.confidence_interval[1]
            - result_low.confidence_interval[0]
        )
        assert ci_width_high > ci_width_low

    def test_low_rd_narrow_ci(self, model: BayesianMatchupModel) -> None:
        # Very low RD → narrow CI
        tight = Glicko2Rating(mu=1.0, phi=0.1, sigma=0.06)
        opponent = Glicko2Rating(mu=0.0, phi=0.1, sigma=0.06)
        result = model.predict(tight, opponent)
        ci_width = (
            result.confidence_interval[1] - result.confidence_interval[0]
        )
        # Should be relatively narrow
        assert ci_width < 0.30


# ---------------------------------------------------------------------------
# TestUpsetProbability
# ---------------------------------------------------------------------------


class TestUpsetProbability:
    def test_underdog_has_positive_upset_prob(
        self, model: BayesianMatchupModel, strong_vs_weak: tuple
    ) -> None:
        strong, weak = strong_vs_weak
        result = model.predict(strong, weak)
        assert result.upset_probability > 0.0

    def test_upset_equals_min_prob(
        self, model: BayesianMatchupModel
    ) -> None:
        home = Glicko2Rating(mu=1.0, phi=0.5)
        away = Glicko2Rating(mu=-0.5, phi=0.5)
        result = model.predict(home, away)
        expected = min(result.home_win_prob, result.away_win_prob)
        assert result.upset_probability == pytest.approx(expected)

    def test_equal_teams_upset_near_half(
        self, small_model: BayesianMatchupModel
    ) -> None:
        r = Glicko2Rating(mu=0.0, phi=0.5, sigma=0.06)
        # No HFA for this test
        no_hfa = BayesianMatchupModel(
            MatchupConfig(n_samples=5_000, home_advantage_elo=0.0)
        )
        result = no_hfa.predict(r, r)
        # Equal teams → upset prob ≈ 0.5
        assert result.upset_probability == pytest.approx(0.5, abs=0.02)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_identical_teams(self, model: BayesianMatchupModel) -> None:
        r = Glicko2Rating(mu=0.0, phi=1.0, sigma=0.06)
        result = model.predict(r, r)
        # With home advantage, prob > 0.5
        assert 0.45 < result.home_win_prob < 0.65

    def test_extreme_ratings(self, model: BayesianMatchupModel) -> None:
        elite = Glicko2Rating(mu=5.0, phi=0.3, sigma=0.06)
        terrible = Glicko2Rating(mu=-5.0, phi=0.3, sigma=0.06)
        result = model.predict(elite, terrible)
        assert result.home_win_prob > 0.999

    def test_very_small_phi(self, model: BayesianMatchupModel) -> None:
        # Near-zero phi should not crash (clamped to 1e-9)
        home = Glicko2Rating(mu=0.5, phi=0.0, sigma=0.06)
        away = Glicko2Rating(mu=0.0, phi=0.0, sigma=0.06)
        result = model.predict(home, away)
        assert 0.0 < result.home_win_prob < 1.0

    def test_very_large_phi(self, model: BayesianMatchupModel) -> None:
        # Very uncertain teams → CI should be wide
        home = Glicko2Rating(mu=0.0, phi=5.0, sigma=0.06)
        away = Glicko2Rating(mu=0.0, phi=5.0, sigma=0.06)
        result = model.predict(home, away)
        ci_width = (
            result.confidence_interval[1] - result.confidence_interval[0]
        )
        assert ci_width > 0.3
