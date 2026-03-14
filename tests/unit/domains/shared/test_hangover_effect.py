"""Tests for the HangoverEffectModel (post-blowout letdown detection)."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.hangover_effect import (
    HangoverEffectConfig,
    HangoverEffectModel,
    HangoverSignal,
)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    """Tests for HangoverEffectConfig defaults and validation."""

    def test_defaults(self) -> None:
        cfg = HangoverEffectConfig()
        assert cfg.blowout_margin == 14
        assert cfg.big_win_margin == 7
        assert cfg.travel_weight == 0.3
        assert cfg.lookback_games == 10
        assert cfg.decay_rate == 0.9

    def test_custom_values(self) -> None:
        cfg = HangoverEffectConfig(
            blowout_margin=5,
            big_win_margin=3,
            travel_weight=0.5,
            lookback_games=5,
            decay_rate=0.8,
        )
        assert cfg.blowout_margin == 5
        assert cfg.big_win_margin == 3

    def test_frozen(self) -> None:
        cfg = HangoverEffectConfig()
        with pytest.raises(AttributeError):
            cfg.blowout_margin = 10  # type: ignore[misc]

    def test_invalid_blowout_margin(self) -> None:
        with pytest.raises(ValueError, match="blowout_margin"):
            HangoverEffectConfig(blowout_margin=0)

    def test_invalid_travel_weight(self) -> None:
        with pytest.raises(ValueError, match="travel_weight"):
            HangoverEffectConfig(travel_weight=1.5)

    def test_invalid_decay_rate(self) -> None:
        with pytest.raises(ValueError, match="decay_rate"):
            HangoverEffectConfig(decay_rate=0.0)


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------


class TestSignal:
    """Tests for HangoverSignal dataclass."""

    def test_defaults(self) -> None:
        sig = HangoverSignal()
        assert sig.letdown_score == 0.0
        assert sig.composite_hangover == 0.0
        assert sig.spread_adjustment == 0.0

    def test_mutable(self) -> None:
        sig = HangoverSignal()
        sig.letdown_score = 0.8
        assert sig.letdown_score == 0.8


# ---------------------------------------------------------------------------
# TestCompute
# ---------------------------------------------------------------------------


class TestCompute:
    """Tests for the main compute() method."""

    def test_blowout_win_high_letdown(self) -> None:
        model = HangoverEffectModel()
        # Team just won by 28 points (NFL blowout)
        signal = model.compute(
            margins=[28.0],
            is_away=[False],
            next_opponent_strength=0.3,
        )
        assert signal.letdown_score > 0.5
        assert signal.composite_hangover > 0.3
        assert signal.spread_adjustment < 0.0

    def test_close_game_low_letdown(self) -> None:
        model = HangoverEffectModel()
        # Close win by 3 points
        signal = model.compute(
            margins=[3.0],
            is_away=[False],
            next_opponent_strength=0.5,
        )
        assert signal.letdown_score < 0.3

    def test_losing_streak_no_letdown(self) -> None:
        model = HangoverEffectModel()
        # All losses
        signal = model.compute(
            margins=[-7.0, -10.0, -3.0],
            is_away=[False, False, False],
            next_opponent_strength=0.5,
        )
        assert signal.letdown_score == 0.0
        assert signal.lookahead_factor == 0.0

    def test_travel_heavy_schedule(self) -> None:
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[14.0, 7.0, 10.0],
            is_away=[True, True, True],
            next_opponent_strength=0.5,
        )
        assert signal.travel_factor > 0.8

    def test_recent_margin_populated(self) -> None:
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[3.0, 7.0, 21.0],
            is_away=[False, False, False],
        )
        assert signal.recent_margin == 21.0


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    """Tests for extract_features() returning correct keys."""

    def test_feature_keys(self) -> None:
        model = HangoverEffectModel()
        features = model.extract_features(
            margins=[14.0, -3.0],
            is_away=[True, False],
            next_opponent_strength=0.5,
        )
        expected_keys = {
            "hangover_letdown_score",
            "hangover_travel_factor",
            "hangover_lookahead_factor",
            "hangover_composite",
            "hangover_spread_adj",
            "hangover_recent_margin",
        }
        assert set(features.keys()) == expected_keys

    def test_feature_values_are_float(self) -> None:
        model = HangoverEffectModel()
        features = model.extract_features(
            margins=[28.0],
            is_away=[True],
        )
        for v in features.values():
            assert isinstance(v, float)


# ---------------------------------------------------------------------------
# TestLetdown
# ---------------------------------------------------------------------------


class TestLetdown:
    """Tests for _compute_letdown()."""

    def test_blowout_high_score(self) -> None:
        model = HangoverEffectModel()
        score = model._compute_letdown([28.0])
        assert score > 0.8

    def test_close_win_low_score(self) -> None:
        model = HangoverEffectModel()
        score = model._compute_letdown([2.0])
        assert score < 0.2

    def test_loss_zero_score(self) -> None:
        model = HangoverEffectModel()
        score = model._compute_letdown([-14.0])
        assert score == 0.0

    def test_decay_weights_recent(self) -> None:
        """More recent blowout should produce higher letdown than older one."""
        model = HangoverEffectModel()
        # Blowout most recent
        score_recent = model._compute_letdown([3.0, 3.0, 28.0])
        # Blowout oldest
        score_old = model._compute_letdown([28.0, 3.0, 3.0])
        assert score_recent > score_old


# ---------------------------------------------------------------------------
# TestTravel
# ---------------------------------------------------------------------------


class TestTravel:
    """Tests for _compute_travel()."""

    def test_all_away(self) -> None:
        model = HangoverEffectModel()
        travel = model._compute_travel([True, True, True])
        assert travel > 0.9

    def test_all_home(self) -> None:
        model = HangoverEffectModel()
        travel = model._compute_travel([False, False, False])
        assert travel == 0.0

    def test_mixed_schedule(self) -> None:
        model = HangoverEffectModel()
        travel = model._compute_travel([True, False, True, False])
        assert 0.2 < travel < 0.8


# ---------------------------------------------------------------------------
# TestLookahead
# ---------------------------------------------------------------------------


class TestLookahead:
    """Tests for _compute_lookahead()."""

    def test_weak_opponent_after_big_win(self) -> None:
        model = HangoverEffectModel()
        # Weak opponent (0.2) after blowout win (margin 21)
        lookahead = model._compute_lookahead(0.2, 21.0)
        assert lookahead > 0.5

    def test_strong_opponent_focus(self) -> None:
        model = HangoverEffectModel()
        # Strong opponent (0.9) -> low distraction even after big win
        lookahead = model._compute_lookahead(0.9, 21.0)
        assert lookahead < 0.2

    def test_loss_no_lookahead(self) -> None:
        model = HangoverEffectModel()
        lookahead = model._compute_lookahead(0.3, -7.0)
        assert lookahead == 0.0


# ---------------------------------------------------------------------------
# TestSpreadAdj
# ---------------------------------------------------------------------------


class TestSpreadAdj:
    """Tests for _compute_spread_adj()."""

    def test_zero_composite(self) -> None:
        model = HangoverEffectModel()
        assert model._compute_spread_adj(0.0) == 0.0

    def test_full_composite(self) -> None:
        model = HangoverEffectModel()
        adj = model._compute_spread_adj(1.0)
        assert adj == -3.0  # -MAX_SPREAD_ADJ

    def test_half_composite(self) -> None:
        model = HangoverEffectModel()
        adj = model._compute_spread_adj(0.5)
        assert adj == pytest.approx(-1.5, abs=0.01)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_empty_margins(self) -> None:
        model = HangoverEffectModel()
        signal = model.compute(margins=[], is_away=[], next_opponent_strength=0.5)
        assert signal.letdown_score == 0.0
        assert signal.composite_hangover == 0.0
        assert signal.spread_adjustment == 0.0

    def test_single_game(self) -> None:
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[14.0],
            is_away=[True],
            next_opponent_strength=0.5,
        )
        assert signal.recent_margin == 14.0
        assert 0.0 <= signal.composite_hangover <= 1.0

    def test_mismatched_array_lengths(self) -> None:
        """is_away shorter than margins should not crash."""
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[14.0, 7.0, 21.0],
            is_away=[True],
            next_opponent_strength=0.5,
        )
        assert 0.0 <= signal.composite_hangover <= 1.0

    def test_all_zeros(self) -> None:
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[0.0, 0.0, 0.0],
            is_away=[False, False, False],
        )
        assert signal.letdown_score == 0.0
        assert signal.travel_factor == 0.0

    def test_opponent_strength_clamped(self) -> None:
        """Out-of-range opponent strength should be clamped."""
        model = HangoverEffectModel()
        signal = model.compute(
            margins=[21.0],
            is_away=[False],
            next_opponent_strength=1.5,
        )
        # Should not crash; strength clamped to 1.0
        assert signal.lookahead_factor == 0.0  # strong opponent -> no distraction
