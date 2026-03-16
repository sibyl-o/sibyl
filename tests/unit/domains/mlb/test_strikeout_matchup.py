"""Tests for MLB StrikeoutMatchupModel (K% interaction with platoon splits)."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.mlb.features.strikeout_matchup import (
    StrikeoutMatchupConfig,
    StrikeoutMatchupModel,
    StrikeoutMatchupSignal,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def model() -> StrikeoutMatchupModel:
    return StrikeoutMatchupModel()


@pytest.fixture()
def custom_model() -> StrikeoutMatchupModel:
    cfg = StrikeoutMatchupConfig(
        min_pa=100,
        regression_pa=100,
        league_avg_k_rate=0.20,
        platoon_split_factor=0.10,
    )
    return StrikeoutMatchupModel(config=cfg)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        cfg = StrikeoutMatchupConfig()
        assert cfg.min_pa == 50
        assert cfg.regression_pa == 200
        assert cfg.league_avg_k_rate == pytest.approx(0.224)
        assert cfg.platoon_split_factor == pytest.approx(0.15)

    def test_custom_values(self):
        cfg = StrikeoutMatchupConfig(min_pa=30, regression_pa=100)
        assert cfg.min_pa == 30
        assert cfg.regression_pa == 100

    def test_frozen(self):
        cfg = StrikeoutMatchupConfig()
        with pytest.raises(AttributeError):
            cfg.min_pa = 999  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------


class TestSignal:
    def test_creation(self):
        sig = StrikeoutMatchupSignal(
            matchup_k_rate=0.25,
            interaction_term=0.28,
            handedness_factor=0.15,
            confidence=0.9,
            pitcher_k_rate=0.30,
            batter_k_rate=0.20,
            regressed_pitcher_k=0.28,
            regressed_batter_k=0.22,
        )
        assert sig.matchup_k_rate == pytest.approx(0.25)
        assert sig.interaction_term == pytest.approx(0.28)

    def test_mutable(self):
        sig = StrikeoutMatchupSignal(
            matchup_k_rate=0.0,
            interaction_term=0.0,
            handedness_factor=0.0,
            confidence=0.0,
            pitcher_k_rate=0.0,
            batter_k_rate=0.0,
            regressed_pitcher_k=0.0,
            regressed_batter_k=0.0,
        )
        sig.matchup_k_rate = 0.99
        assert sig.matchup_k_rate == pytest.approx(0.99)


# ---------------------------------------------------------------------------
# TestPredict
# ---------------------------------------------------------------------------


class TestPredict:
    def test_basic_r_vs_r(self, model: StrikeoutMatchupModel):
        """RHP vs RHB with decent samples."""
        sig = model.predict(
            pitcher_k_rate=0.28,
            pitcher_pa=500,
            batter_k_rate=0.22,
            batter_pa=400,
            pitcher_hand="R",
            batter_hand="R",
        )
        # Same hand → positive platoon → higher K.
        assert sig.handedness_factor == pytest.approx(0.15)
        assert 0.0 <= sig.matchup_k_rate <= 1.0
        assert sig.confidence > 0.9

    def test_l_vs_r_platoon_advantage(self, model: StrikeoutMatchupModel):
        """LHP vs RHB (opposite hand) → lower K."""
        sig = model.predict(
            pitcher_k_rate=0.28,
            pitcher_pa=500,
            batter_k_rate=0.22,
            batter_pa=400,
            pitcher_hand="L",
            batter_hand="R",
        )
        assert sig.handedness_factor == pytest.approx(-0.15)

    def test_high_k_pitcher_vs_low_k_batter(self, model: StrikeoutMatchupModel):
        """Elite strikeout pitcher vs contact hitter."""
        sig = model.predict(
            pitcher_k_rate=0.35,
            pitcher_pa=600,
            batter_k_rate=0.12,
            batter_pa=500,
            pitcher_hand="R",
            batter_hand="R",
        )
        # Interaction should be moderate (high * low / league).
        assert sig.interaction_term < 0.224  # below league avg interaction
        assert sig.matchup_k_rate >= 0.0

    def test_small_sample_regression(self, model: StrikeoutMatchupModel):
        """Small samples should be pulled strongly toward league average."""
        sig = model.predict(
            pitcher_k_rate=0.50,
            pitcher_pa=10,
            batter_k_rate=0.50,
            batter_pa=10,
        )
        # With only 10 PA each, regressed rates should be much closer
        # to 0.224 than to 0.50.
        assert sig.regressed_pitcher_k < 0.35
        assert sig.regressed_batter_k < 0.35


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_correct_keys(self, model: StrikeoutMatchupModel):
        feats = model.extract_features(
            pitcher_k_rate=0.25,
            pitcher_pa=300,
            batter_k_rate=0.20,
            batter_pa=250,
        )
        expected_keys = {
            "matchup_k_rate",
            "interaction_term",
            "handedness_factor",
            "confidence",
            "pitcher_k_rate",
            "batter_k_rate",
            "regressed_pitcher_k",
            "regressed_batter_k",
        }
        assert set(feats.keys()) == expected_keys

    def test_values_are_floats(self, model: StrikeoutMatchupModel):
        feats = model.extract_features(
            pitcher_k_rate=0.25,
            pitcher_pa=300,
            batter_k_rate=0.20,
            batter_pa=250,
        )
        for v in feats.values():
            assert isinstance(v, float)

    def test_matches_predict(self, model: StrikeoutMatchupModel):
        """Feature dict values should match predict() signal."""
        kwargs = dict(
            pitcher_k_rate=0.30,
            pitcher_pa=400,
            batter_k_rate=0.18,
            batter_pa=350,
            pitcher_hand="L",
            batter_hand="L",
        )
        sig = model.predict(**kwargs)
        feats = model.extract_features(**kwargs)
        assert feats["matchup_k_rate"] == pytest.approx(sig.matchup_k_rate)
        assert feats["interaction_term"] == pytest.approx(sig.interaction_term)
        assert feats["handedness_factor"] == pytest.approx(sig.handedness_factor)


# ---------------------------------------------------------------------------
# TestRegressToMean
# ---------------------------------------------------------------------------


class TestRegressToMean:
    def test_large_sample_near_observed(self, model: StrikeoutMatchupModel):
        """With many PA, regressed rate stays near the observed rate."""
        result = model._regress_to_mean(0.30, 10000)
        assert result == pytest.approx(0.30, abs=0.01)

    def test_small_sample_near_league_avg(self, model: StrikeoutMatchupModel):
        """With few PA, regressed rate is pulled toward league average."""
        result = model._regress_to_mean(0.50, 1)
        assert result == pytest.approx(0.224, abs=0.01)

    def test_zero_pa(self, model: StrikeoutMatchupModel):
        """Zero PA → exactly the league average."""
        result = model._regress_to_mean(0.50, 0)
        assert result == pytest.approx(0.224)

    def test_negative_pa_treated_as_zero(self, model: StrikeoutMatchupModel):
        """Negative PA should be clamped to 0."""
        result = model._regress_to_mean(0.50, -10)
        assert result == pytest.approx(0.224)


# ---------------------------------------------------------------------------
# TestInteraction
# ---------------------------------------------------------------------------


class TestInteraction:
    def test_high_k_matchup(self, model: StrikeoutMatchupModel):
        """Both high K → interaction above league average."""
        result = model._compute_interaction(0.30, 0.30)
        # 0.30 * 0.30 / 0.224 ≈ 0.4018
        assert result > 0.224

    def test_low_k_matchup(self, model: StrikeoutMatchupModel):
        """Both low K → interaction below league average."""
        result = model._compute_interaction(0.15, 0.15)
        # 0.15 * 0.15 / 0.224 ≈ 0.1004
        assert result < 0.224

    def test_league_average(self, model: StrikeoutMatchupModel):
        """Both at league average → interaction equals league average."""
        league_k = 0.224
        result = model._compute_interaction(league_k, league_k)
        assert result == pytest.approx(league_k)


# ---------------------------------------------------------------------------
# TestPlatoonAdjustment
# ---------------------------------------------------------------------------


class TestPlatoonAdjustment:
    def test_same_hand_r_vs_r(self, model: StrikeoutMatchupModel):
        result = model._platoon_adjustment("R", "R")
        assert result == pytest.approx(0.15)

    def test_same_hand_l_vs_l(self, model: StrikeoutMatchupModel):
        result = model._platoon_adjustment("L", "L")
        assert result == pytest.approx(0.15)

    def test_opposite_hand_r_vs_l(self, model: StrikeoutMatchupModel):
        result = model._platoon_adjustment("R", "L")
        assert result == pytest.approx(-0.15)

    def test_opposite_hand_l_vs_r(self, model: StrikeoutMatchupModel):
        result = model._platoon_adjustment("L", "R")
        assert result == pytest.approx(-0.15)

    def test_switch_hitter_neutral(self, model: StrikeoutMatchupModel):
        """Switch hitters neutralise the platoon adjustment."""
        result = model._platoon_adjustment("R", "S")
        assert result == pytest.approx(0.0)

    def test_switch_hitter_vs_lhp(self, model: StrikeoutMatchupModel):
        result = model._platoon_adjustment("L", "S")
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestConfidence
# ---------------------------------------------------------------------------


class TestConfidence:
    def test_high_pa(self, model: StrikeoutMatchupModel):
        """Both above min_pa → confidence = 1.0."""
        result = model._compute_confidence(500, 400)
        assert result == pytest.approx(1.0)

    def test_low_pa(self, model: StrikeoutMatchupModel):
        """Both below min_pa → confidence < 1.0."""
        result = model._compute_confidence(25, 30)
        assert result == pytest.approx(25 / 50)

    def test_zero_pa(self, model: StrikeoutMatchupModel):
        """Zero PA → confidence = 0.0."""
        result = model._compute_confidence(0, 0)
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_zero_rates(self, model: StrikeoutMatchupModel):
        """Zero K rates should produce valid output without errors."""
        sig = model.predict(
            pitcher_k_rate=0.0,
            pitcher_pa=500,
            batter_k_rate=0.0,
            batter_pa=500,
        )
        assert sig.matchup_k_rate >= 0.0
        assert math.isfinite(sig.matchup_k_rate)

    def test_max_rates(self, model: StrikeoutMatchupModel):
        """K rate of 1.0 should be clamped within [0, 1]."""
        sig = model.predict(
            pitcher_k_rate=1.0,
            pitcher_pa=1000,
            batter_k_rate=1.0,
            batter_pa=1000,
        )
        assert 0.0 <= sig.matchup_k_rate <= 1.0

    def test_invalid_hand_defaults_to_r(self, model: StrikeoutMatchupModel):
        """Invalid hand codes should default to 'R'."""
        sig_invalid = model.predict(
            pitcher_k_rate=0.25,
            pitcher_pa=300,
            batter_k_rate=0.20,
            batter_pa=300,
            pitcher_hand="X",
            batter_hand="Z",
        )
        sig_r = model.predict(
            pitcher_k_rate=0.25,
            pitcher_pa=300,
            batter_k_rate=0.20,
            batter_pa=300,
            pitcher_hand="R",
            batter_hand="R",
        )
        assert sig_invalid.matchup_k_rate == pytest.approx(sig_r.matchup_k_rate)
        assert sig_invalid.handedness_factor == pytest.approx(sig_r.handedness_factor)
