"""Tests for PersonnelParkAdjuster — handedness-adjusted park factors."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.mlb.features.personnel_park import (
    _FEATURE_NAMES,
    PersonnelParkAdjuster,
    PersonnelParkConfig,
    PersonnelParkSignal,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def adjuster() -> PersonnelParkAdjuster:
    return PersonnelParkAdjuster()


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        cfg = PersonnelParkConfig()
        assert cfg.handedness_weight == 0.5
        assert cfg.platoon_split_window == 60
        assert cfg.min_at_bats == 50
        assert cfg.neutral_park_factor == 1.0

    def test_custom(self):
        cfg = PersonnelParkConfig(handedness_weight=0.8, min_at_bats=100)
        assert cfg.handedness_weight == 0.8
        assert cfg.min_at_bats == 100

    def test_frozen(self):
        cfg = PersonnelParkConfig()
        with pytest.raises(AttributeError):
            cfg.handedness_weight = 0.9  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------


class TestSignal:
    def test_creation(self):
        sig = PersonnelParkSignal(
            adjusted_park_factor=1.20,
            roster_lhb_pct=0.6,
            roster_rhb_pct=0.3,
            roster_shb_pct=0.1,
            park_handedness_interaction=0.05,
            raw_park_factor=1.15,
            handedness_adjustment=0.05,
        )
        assert sig.adjusted_park_factor == pytest.approx(1.20)
        assert sig.roster_lhb_pct == pytest.approx(0.6)
        assert sig.raw_park_factor == pytest.approx(1.15)

    def test_mutable(self):
        sig = PersonnelParkSignal(
            adjusted_park_factor=1.0,
            roster_lhb_pct=0.5,
            roster_rhb_pct=0.5,
            roster_shb_pct=0.0,
            park_handedness_interaction=0.0,
            raw_park_factor=1.0,
            handedness_adjustment=0.0,
        )
        sig.adjusted_park_factor = 1.1
        assert sig.adjusted_park_factor == pytest.approx(1.1)


# ---------------------------------------------------------------------------
# TestAdjust
# ---------------------------------------------------------------------------


class TestAdjust:
    def test_lhb_heavy_in_lhb_park(self, adjuster: PersonnelParkAdjuster):
        """LHB-heavy lineup in LHB-favoring park -> positive interaction."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["L", "L", "L", "L", "L", "L", "R", "R", "R"],
            park_lhb_factor=1.25,
            park_rhb_factor=1.05,
        )
        assert signal.park_handedness_interaction > 0
        assert signal.adjusted_park_factor > signal.raw_park_factor

    def test_rhb_heavy_in_lhb_park(self, adjuster: PersonnelParkAdjuster):
        """RHB-heavy lineup in LHB-favoring park -> lower interaction."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["R", "R", "R", "R", "R", "R", "L", "L", "L"],
            park_lhb_factor=1.25,
            park_rhb_factor=0.95,
        )
        # RHB-heavy means most of the lineup faces the weaker side
        # park_rhb_factor=0.95 < neutral, so rhb benefit is negative
        # interaction should be less favorable
        assert signal.park_handedness_interaction < signal.raw_park_factor

    def test_balanced_lineup(self, adjuster: PersonnelParkAdjuster):
        """50/50 lineup -> interaction near zero without split factors."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["L", "L", "L", "R", "R", "R"],
        )
        assert signal.park_handedness_interaction == pytest.approx(0.0, abs=0.01)

    def test_with_split_factors(self, adjuster: PersonnelParkAdjuster):
        """Split park factors produce richer interaction."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["L", "L", "L", "L", "R"],
            park_lhb_factor=1.30,
            park_rhb_factor=0.90,
        )
        assert signal.adjusted_park_factor != signal.raw_park_factor
        assert signal.handedness_adjustment != 0.0

    def test_without_split_factors(self, adjuster: PersonnelParkAdjuster):
        """Without split factors, uses imbalance * deviation from neutral."""
        signal = adjuster.adjust(
            park_factor=1.20,
            lineup_handedness=["L", "L", "L", "L", "L"],
        )
        # lhb_pct=1.0, imbalance=0.5, park_deviation=0.20
        # interaction = 0.5 * 0.20 = 0.10
        expected_interaction = 0.5 * (1.20 - 1.0)
        assert signal.park_handedness_interaction == pytest.approx(
            expected_interaction,
            abs=1e-9,
        )

    def test_raw_park_factor_preserved(self, adjuster: PersonnelParkAdjuster):
        """Raw park factor should be returned unchanged."""
        signal = adjuster.adjust(
            park_factor=0.95,
            lineup_handedness=["L", "R", "S"],
        )
        assert signal.raw_park_factor == pytest.approx(0.95)

    def test_adjustment_equals_difference(self, adjuster: PersonnelParkAdjuster):
        """adjustment = adjusted - raw."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["L", "L", "R"],
            park_lhb_factor=1.20,
            park_rhb_factor=1.00,
        )
        delta = signal.adjusted_park_factor - signal.raw_park_factor
        assert signal.handedness_adjustment == pytest.approx(delta, abs=1e-9)


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_correct_keys(self, adjuster: PersonnelParkAdjuster):
        features = adjuster.extract_features(
            park_factor=1.10,
            lineup_handedness=["L", "R", "S"],
        )
        assert set(features.keys()) == set(_FEATURE_NAMES)

    def test_values_are_float(self, adjuster: PersonnelParkAdjuster):
        features = adjuster.extract_features(
            park_factor=1.10,
            lineup_handedness=["L", "R", "S", "L"],
        )
        for k, v in features.items():
            assert isinstance(v, float), f"{k} should be float, got {type(v)}"

    def test_consistent_with_adjust(self, adjuster: PersonnelParkAdjuster):
        """Features should match signal values."""
        lineup = ["L", "L", "R", "S"]
        signal = adjuster.adjust(1.15, lineup, 1.20, 1.05)
        features = adjuster.extract_features(1.15, lineup, 1.20, 1.05)
        assert features["pp_adjusted_park_factor"] == pytest.approx(
            signal.adjusted_park_factor,
        )
        assert features["pp_roster_lhb_pct"] == pytest.approx(
            signal.roster_lhb_pct,
        )


# ---------------------------------------------------------------------------
# TestHandednessPcts
# ---------------------------------------------------------------------------


class TestHandednessPcts:
    def test_all_left(self, adjuster: PersonnelParkAdjuster):
        lhb, rhb, shb = adjuster._compute_handedness_pcts(["L", "L", "L"])
        assert lhb == pytest.approx(1.0)
        assert rhb == pytest.approx(0.0)
        assert shb == pytest.approx(0.0)

    def test_all_right(self, adjuster: PersonnelParkAdjuster):
        lhb, rhb, shb = adjuster._compute_handedness_pcts(["R", "R", "R"])
        assert lhb == pytest.approx(0.0)
        assert rhb == pytest.approx(1.0)
        assert shb == pytest.approx(0.0)

    def test_mixed(self, adjuster: PersonnelParkAdjuster):
        lhb, rhb, shb = adjuster._compute_handedness_pcts(
            ["L", "R", "L", "R"],
        )
        assert lhb == pytest.approx(0.5)
        assert rhb == pytest.approx(0.5)
        assert shb == pytest.approx(0.0)

    def test_with_switch_hitters(self, adjuster: PersonnelParkAdjuster):
        lhb, rhb, shb = adjuster._compute_handedness_pcts(
            ["L", "R", "S", "S"],
        )
        assert lhb == pytest.approx(0.25)
        assert rhb == pytest.approx(0.25)
        assert shb == pytest.approx(0.50)

    def test_sum_to_one(self, adjuster: PersonnelParkAdjuster):
        """L + R + S percentages should sum to <=1.0 for valid codes."""
        lhb, rhb, shb = adjuster._compute_handedness_pcts(
            ["L", "R", "S", "L", "R"],
        )
        assert lhb + rhb + shb == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestInteraction
# ---------------------------------------------------------------------------


class TestInteraction:
    def test_favorable_with_splits(self, adjuster: PersonnelParkAdjuster):
        """High LHB% in LHB-favoring park -> positive interaction."""
        interaction = adjuster._compute_interaction(
            park_factor=1.10,
            lhb_pct=0.8,
            park_lhb_factor=1.25,
            park_rhb_factor=1.00,
        )
        assert interaction > 0

    def test_unfavorable_with_splits(self, adjuster: PersonnelParkAdjuster):
        """High LHB% in park that suppresses LHB -> negative interaction."""
        interaction = adjuster._compute_interaction(
            park_factor=1.10,
            lhb_pct=0.8,
            park_lhb_factor=0.85,
            park_rhb_factor=1.20,
        )
        assert interaction < 0

    def test_neutral_balanced(self, adjuster: PersonnelParkAdjuster):
        """50/50 lineup in neutral park -> zero interaction (no splits)."""
        interaction = adjuster._compute_interaction(
            park_factor=1.0,
            lhb_pct=0.5,
            park_lhb_factor=None,
            park_rhb_factor=None,
        )
        assert interaction == pytest.approx(0.0)

    def test_neutral_with_equal_splits(self, adjuster: PersonnelParkAdjuster):
        """Equal split factors at neutral -> zero interaction."""
        interaction = adjuster._compute_interaction(
            park_factor=1.0,
            lhb_pct=0.5,
            park_lhb_factor=1.0,
            park_rhb_factor=1.0,
        )
        assert interaction == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_lineup(self, adjuster: PersonnelParkAdjuster):
        """Empty lineup -> all pcts zero, neutral adjustment."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=[],
        )
        assert signal.roster_lhb_pct == 0.0
        assert signal.roster_rhb_pct == 0.0
        assert signal.roster_shb_pct == 0.0
        # With 0 lhb_pct, imbalance = -0.5, park_dev = 0.10
        # interaction = -0.5 * 0.10 = -0.05
        assert signal.adjusted_park_factor != float("inf")
        assert not math.isnan(signal.adjusted_park_factor)

    def test_single_batter(self, adjuster: PersonnelParkAdjuster):
        """Single batter lineup should still work."""
        signal = adjuster.adjust(
            park_factor=1.05,
            lineup_handedness=["L"],
        )
        assert signal.roster_lhb_pct == pytest.approx(1.0)
        assert signal.roster_rhb_pct == pytest.approx(0.0)

    def test_all_switch_hitters(self, adjuster: PersonnelParkAdjuster):
        """All switch hitters -> zero L/R pcts."""
        signal = adjuster.adjust(
            park_factor=1.10,
            lineup_handedness=["S", "S", "S", "S"],
        )
        assert signal.roster_lhb_pct == pytest.approx(0.0)
        assert signal.roster_rhb_pct == pytest.approx(0.0)
        assert signal.roster_shb_pct == pytest.approx(1.0)

    def test_custom_weight_zero_no_adjustment(self):
        """handedness_weight=0 means no adjustment at all."""
        cfg = PersonnelParkConfig(handedness_weight=0.0)
        adj = PersonnelParkAdjuster(config=cfg)
        signal = adj.adjust(
            park_factor=1.20,
            lineup_handedness=["L", "L", "L", "L", "L"],
        )
        assert signal.adjusted_park_factor == pytest.approx(1.20)
        assert signal.handedness_adjustment == pytest.approx(0.0)
