"""Tests for WinStrengthCalculator — quality-of-win metrics."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.win_strength import (
    WinStrengthCalculator,
    WinStrengthConfig,
    WinStrengthSignal,
)

# ------------------------------------------------------------------
# TestConfig
# ------------------------------------------------------------------


class TestConfig:
    """WinStrengthConfig frozen dataclass tests."""

    def test_defaults(self):
        cfg = WinStrengthConfig()
        assert cfg.blowout_margin == 14
        assert cfg.close_margin == 3
        assert cfg.decay_rate == 0.95
        assert cfg.lookback_games == 20
        assert cfg.dominance_threshold == 0.6

    def test_custom(self):
        cfg = WinStrengthConfig(blowout_margin=5, close_margin=1, decay_rate=0.9)
        assert cfg.blowout_margin == 5
        assert cfg.close_margin == 1
        assert cfg.decay_rate == 0.9

    def test_frozen(self):
        cfg = WinStrengthConfig()
        with pytest.raises(AttributeError):
            cfg.blowout_margin = 10  # type: ignore[misc]


# ------------------------------------------------------------------
# TestSignal
# ------------------------------------------------------------------


class TestSignal:
    """WinStrengthSignal mutable dataclass tests."""

    def test_creation(self):
        sig = WinStrengthSignal(
            quality_score=0.8,
            close_win_pct=0.2,
            blowout_pct=0.5,
            dominance_index=12.0,
            consistency=0.7,
            win_pct=0.75,
            avg_margin=8.0,
        )
        assert sig.quality_score == 0.8
        assert sig.avg_margin == 8.0

    def test_mutable(self):
        sig = WinStrengthSignal(
            quality_score=0.0,
            close_win_pct=0.0,
            blowout_pct=0.0,
            dominance_index=0.0,
            consistency=0.0,
            win_pct=0.0,
            avg_margin=0.0,
        )
        sig.quality_score = 0.99
        assert sig.quality_score == 0.99


# ------------------------------------------------------------------
# TestCompute
# ------------------------------------------------------------------


class TestCompute:
    """Tests for compute() with various margin profiles."""

    def test_all_blowouts(self):
        """Team wins every game by >= blowout_margin."""
        calc = WinStrengthCalculator()
        signal = calc.compute([14, 21, 17, 28, 14])
        assert signal.blowout_pct == 1.0
        assert signal.close_win_pct == 0.0
        assert signal.win_pct == 1.0
        assert signal.avg_margin > 0

    def test_all_close_wins(self):
        """Team wins every game by <= close_margin."""
        calc = WinStrengthCalculator()
        signal = calc.compute([1, 2, 3, 1, 2])
        assert signal.close_win_pct == 1.0
        assert signal.blowout_pct == 0.0
        assert signal.win_pct == 1.0

    def test_mixed_margins(self):
        """Mix of blowouts, close wins, and losses."""
        calc = WinStrengthCalculator()
        # 4 wins (14, 3, 21, 1) + 2 losses (-7, -10)
        signal = calc.compute([14, 3, -7, 21, 1, -10])
        assert 0.0 < signal.win_pct < 1.0
        assert signal.close_win_pct > 0  # 3 and 1 are close wins
        assert signal.blowout_pct > 0  # 14 and 21 are blowouts

    def test_losing_team(self):
        """Team that loses every game."""
        calc = WinStrengthCalculator()
        signal = calc.compute([-7, -14, -3, -21])
        assert signal.win_pct == 0.0
        assert signal.close_win_pct == 0.0
        assert signal.blowout_pct == 0.0
        assert signal.dominance_index == 0.0
        assert signal.avg_margin < 0

    def test_perfect_record(self):
        """Undefeated team with varied margins."""
        calc = WinStrengthCalculator()
        signal = calc.compute([7, 10, 14, 21, 3, 17])
        assert signal.win_pct == 1.0
        assert signal.quality_score > 0.5


# ------------------------------------------------------------------
# TestExtractFeatures
# ------------------------------------------------------------------


class TestExtractFeatures:
    """Tests for extract_features() — flat feature dict."""

    def test_correct_keys(self):
        calc = WinStrengthCalculator()
        feats = calc.extract_features([10, -3, 7, 14])
        expected_keys = {
            "ws_quality_score",
            "ws_close_win_pct",
            "ws_blowout_pct",
            "ws_dominance_index",
            "ws_consistency",
            "ws_win_pct",
            "ws_avg_margin",
        }
        assert set(feats.keys()) == expected_keys

    def test_values_match_compute(self):
        calc = WinStrengthCalculator()
        margins = [10, -3, 7, 14]
        feats = calc.extract_features(margins)
        signal = calc.compute(margins)
        assert feats["ws_quality_score"] == pytest.approx(signal.quality_score)
        assert feats["ws_avg_margin"] == pytest.approx(signal.avg_margin)


# ------------------------------------------------------------------
# TestQualityScore
# ------------------------------------------------------------------


class TestQualityScore:
    """Tests for the composite quality_score."""

    def test_dominant_team_high(self):
        """Team that blows out opponents should have high quality."""
        calc = WinStrengthCalculator()
        signal = calc.compute([14, 21, 28, 17, 14])
        assert signal.quality_score > 0.7

    def test_struggling_team_low(self):
        """Team that barely wins should have low quality."""
        calc = WinStrengthCalculator()
        signal = calc.compute([1, 2, 1, 3, 2])
        assert signal.quality_score < 0.5

    def test_quality_bounded(self):
        """Quality score should be in [0, 1]."""
        calc = WinStrengthCalculator()
        for margins in [[100, 200], [-50, -100], [1], [14, -14]]:
            signal = calc.compute(margins)
            assert 0.0 <= signal.quality_score <= 1.0


# ------------------------------------------------------------------
# TestCloseWinPct
# ------------------------------------------------------------------


class TestCloseWinPct:
    """Tests for close win percentage."""

    def test_all_close(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([1, 2, 3])
        assert signal.close_win_pct == 1.0

    def test_none_close(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([14, 21, 28])
        assert signal.close_win_pct == 0.0

    def test_excludes_losses(self):
        """Losses should not count toward close_win_pct."""
        calc = WinStrengthCalculator()
        # 1 close win (2) + 1 blowout win (14) + 1 close loss (-2)
        signal = calc.compute([2, 14, -2])
        # 1 close win out of 2 total wins = 0.5
        assert signal.close_win_pct == pytest.approx(0.5)


# ------------------------------------------------------------------
# TestBlowoutPct
# ------------------------------------------------------------------


class TestBlowoutPct:
    """Tests for blowout percentage."""

    def test_all_blowouts(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([14, 21, 28])
        assert signal.blowout_pct == 1.0

    def test_none_blowouts(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([1, 3, 7])
        assert signal.blowout_pct == 0.0

    def test_mlb_scale(self):
        """MLB blowout margin = 5, close margin = 1."""
        cfg = WinStrengthConfig(blowout_margin=5, close_margin=1)
        calc = WinStrengthCalculator(config=cfg)
        signal = calc.compute([5, 1, 3, 8, 2])
        # Blowouts: 5, 8 => 2/5 = 0.4
        assert signal.blowout_pct == pytest.approx(0.4)


# ------------------------------------------------------------------
# TestDominanceIndex
# ------------------------------------------------------------------


class TestDominanceIndex:
    """Tests for recency-weighted dominance index."""

    def test_decay_weighting(self):
        """More recent wins should be weighted more heavily."""
        calc = WinStrengthCalculator(config=WinStrengthConfig(decay_rate=0.5))
        # Old blowout, recent squeaker
        signal_recent_close = calc.compute([28, 1])
        # Old squeaker, recent blowout
        signal_recent_blowout = calc.compute([1, 28])
        # Recent blowout should produce higher dominance
        assert signal_recent_blowout.dominance_index > signal_recent_close.dominance_index

    def test_no_wins_zero(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([-7, -14, -3])
        assert signal.dominance_index == 0.0

    def test_single_win(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([10])
        assert signal.dominance_index == pytest.approx(10.0)


# ------------------------------------------------------------------
# TestConsistency
# ------------------------------------------------------------------


class TestConsistency:
    """Tests for consistency metric (1 - CV)."""

    def test_perfectly_consistent(self):
        """Same margin every game => consistency = 1.0 (std=0)."""
        calc = WinStrengthCalculator()
        signal = calc.compute([7, 7, 7, 7])
        assert signal.consistency == pytest.approx(1.0)

    def test_high_variance_low_consistency(self):
        """Wild swings => low consistency."""
        calc = WinStrengthCalculator()
        signal = calc.compute([1, 28, -14, 21, -7])
        assert signal.consistency < 0.5


# ------------------------------------------------------------------
# TestEdgeCases
# ------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases: empty, single, all losses, zero margins."""

    def test_empty_margins(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([])
        assert signal.quality_score == 0.0
        assert signal.win_pct == 0.0
        assert signal.avg_margin == 0.0
        assert signal.dominance_index == 0.0
        assert signal.consistency == 0.0
        assert signal.close_win_pct == 0.0
        assert signal.blowout_pct == 0.0

    def test_single_game_win(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([7])
        assert signal.win_pct == 1.0
        assert signal.consistency == 1.0
        assert signal.avg_margin == 7.0

    def test_single_game_loss(self):
        calc = WinStrengthCalculator()
        signal = calc.compute([-7])
        assert signal.win_pct == 0.0
        assert signal.dominance_index == 0.0

    def test_all_zero_margins(self):
        """Ties / zero margins: no wins, no losses."""
        calc = WinStrengthCalculator()
        signal = calc.compute([0, 0, 0])
        assert signal.win_pct == 0.0
        assert signal.close_win_pct == 0.0
        assert signal.blowout_pct == 0.0
        assert signal.dominance_index == 0.0
        assert signal.avg_margin == 0.0

    def test_lookback_truncation(self):
        """Only the most recent lookback_games margins are used."""
        cfg = WinStrengthConfig(lookback_games=3)
        calc = WinStrengthCalculator(config=cfg)
        # First 5 are huge wins, last 3 are losses
        margins = [100, 100, 100, 100, 100, -1, -2, -3]
        signal = calc.compute(margins)
        # Should only see the last 3 (all losses)
        assert signal.win_pct == 0.0

    def test_extract_features_empty(self):
        calc = WinStrengthCalculator()
        feats = calc.extract_features([])
        assert all(v == 0.0 for v in feats.values())
