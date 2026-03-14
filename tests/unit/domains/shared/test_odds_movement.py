"""Tests for the OddsMovementTracker (sharp line movement detection)."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.odds_movement import (
    OddsMovementConfig,
    OddsMovementSignal,
    OddsMovementTracker,
    OddsSnapshot,
)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    """Tests for OddsMovementConfig defaults and immutability."""

    def test_defaults(self) -> None:
        cfg = OddsMovementConfig()
        assert cfg.sharp_threshold_pct == 2.0
        assert cfg.min_time_window_mins == 30
        assert cfg.decay_rate == 0.95
        assert cfg.reverse_move_threshold == 1.5
        assert cfg.velocity_window_mins == 60

    def test_custom_values(self) -> None:
        cfg = OddsMovementConfig(
            sharp_threshold_pct=3.0,
            min_time_window_mins=15,
            decay_rate=0.9,
            reverse_move_threshold=2.0,
            velocity_window_mins=120,
        )
        assert cfg.sharp_threshold_pct == 3.0
        assert cfg.min_time_window_mins == 15

    def test_frozen(self) -> None:
        cfg = OddsMovementConfig()
        with pytest.raises(AttributeError):
            cfg.sharp_threshold_pct = 5.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestOddsSnapshot
# ---------------------------------------------------------------------------


class TestOddsSnapshot:
    """Tests for OddsSnapshot frozen dataclass."""

    def test_creation(self) -> None:
        snap = OddsSnapshot(timestamp_mins=10.0, price=55.0)
        assert snap.timestamp_mins == 10.0
        assert snap.price == 55.0

    def test_frozen(self) -> None:
        snap = OddsSnapshot(timestamp_mins=0, price=50)
        with pytest.raises(AttributeError):
            snap.price = 60  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------


class TestSignal:
    """Tests for OddsMovementSignal mutable dataclass."""

    def test_defaults(self) -> None:
        sig = OddsMovementSignal()
        assert sig.steam_move == 0.0
        assert sig.reverse_line_move == 0.0
        assert sig.sharp_direction == "none"
        assert sig.movement_velocity == 0.0
        assert sig.total_movement == 0.0
        assert sig.n_movements == 0
        assert sig.is_steam is False

    def test_mutable(self) -> None:
        sig = OddsMovementSignal()
        sig.steam_move = 3.5
        sig.is_steam = True
        assert sig.steam_move == 3.5
        assert sig.is_steam is True


# ---------------------------------------------------------------------------
# TestAnalyze
# ---------------------------------------------------------------------------


class TestAnalyze:
    """Tests for the main analyze() method."""

    def test_sharp_up_move(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=15, price=50),
            OddsSnapshot(timestamp_mins=35, price=53),  # +3 in 35 mins
            OddsSnapshot(timestamp_mins=50, price=54),
        ]
        signal = tracker.analyze(snapshots)
        assert signal.is_steam is True
        assert signal.sharp_direction == "up"
        assert signal.steam_move > 0
        assert signal.n_movements >= 1

    def test_sharp_down_move(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=55),
            OddsSnapshot(timestamp_mins=10, price=55),
            OddsSnapshot(timestamp_mins=40, price=52),  # -3 in 40 mins
        ]
        signal = tracker.analyze(snapshots)
        assert signal.is_steam is True
        assert signal.sharp_direction == "down"
        assert signal.steam_move < 0

    def test_no_movement(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=30, price=50),
            OddsSnapshot(timestamp_mins=60, price=50),
        ]
        signal = tracker.analyze(snapshots)
        assert signal.is_steam is False
        assert signal.sharp_direction == "none"
        assert signal.steam_move == 0.0
        assert signal.n_movements == 0

    def test_gradual_drift(self) -> None:
        """Gradual drift below threshold should not trigger steam."""
        tracker = OddsMovementTracker(
            OddsMovementConfig(sharp_threshold_pct=3.0)
        )
        # Each step is +0.5 cent — never crosses 3.0 threshold in any window
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=30, price=50.5),
            OddsSnapshot(timestamp_mins=60, price=51.0),
            OddsSnapshot(timestamp_mins=90, price=51.5),
            OddsSnapshot(timestamp_mins=120, price=52.0),
        ]
        signal = tracker.analyze(snapshots)
        # total move is 2.0 which is < 3.0 threshold
        assert signal.is_steam is False

    def test_reverse_line_move_detected(self) -> None:
        tracker = OddsMovementTracker()
        # Price goes up initially then reverses down sharply
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=15, price=52),
            OddsSnapshot(timestamp_mins=30, price=53),
            OddsSnapshot(timestamp_mins=45, price=51),  # reverse
            OddsSnapshot(timestamp_mins=60, price=50),  # reverse continues
        ]
        signal = tracker.analyze(snapshots)
        assert signal.reverse_line_move > 0


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    """Tests for extract_features() returning correct keys and types."""

    def test_correct_keys(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=30, price=53),
            OddsSnapshot(timestamp_mins=60, price=54),
        ]
        features = tracker.extract_features(snapshots)
        expected_keys = {
            "odds_steam_move",
            "odds_reverse_line_move",
            "odds_sharp_direction_up",
            "odds_sharp_direction_down",
            "odds_movement_velocity",
            "odds_total_movement",
            "odds_n_movements",
            "odds_is_steam",
        }
        assert set(features.keys()) == expected_keys

    def test_values_are_float(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=60, price=55),
        ]
        features = tracker.extract_features(snapshots)
        for v in features.values():
            assert isinstance(v, float)


# ---------------------------------------------------------------------------
# TestDetectSteamMoves
# ---------------------------------------------------------------------------


class TestDetectSteamMoves:
    """Tests for _detect_steam_moves()."""

    def test_one_sharp_move(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=35, price=53),  # +3 over 35 mins
        ]
        moves = tracker._detect_steam_moves(snapshots)
        assert len(moves) == 1
        assert moves[0][1] == pytest.approx(3.0)

    def test_multiple_sharp_moves(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=35, price=53),  # +3
            OddsSnapshot(timestamp_mins=70, price=56),  # +3 more from idx 1
        ]
        moves = tracker._detect_steam_moves(snapshots)
        assert len(moves) >= 2

    def test_no_sharp_moves(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=35, price=51),  # only +1
        ]
        moves = tracker._detect_steam_moves(snapshots)
        assert len(moves) == 0


# ---------------------------------------------------------------------------
# TestReverseLineMove
# ---------------------------------------------------------------------------


class TestReverseLineMove:
    """Tests for _detect_reverse_line_move()."""

    def test_classic_reverse(self) -> None:
        tracker = OddsMovementTracker()
        # Price rises then falls sharply
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=20, price=53),
            OddsSnapshot(timestamp_mins=40, price=54),
            OddsSnapshot(timestamp_mins=60, price=51),  # reversal
        ]
        mag = tracker._detect_reverse_line_move(snapshots)
        assert mag > 0

    def test_no_reverse(self) -> None:
        tracker = OddsMovementTracker()
        # Monotonically increasing — no reverse
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=20, price=52),
            OddsSnapshot(timestamp_mins=40, price=54),
            OddsSnapshot(timestamp_mins=60, price=56),
        ]
        mag = tracker._detect_reverse_line_move(snapshots)
        assert mag == 0.0


# ---------------------------------------------------------------------------
# TestVelocity
# ---------------------------------------------------------------------------


class TestVelocity:
    """Tests for _compute_velocity()."""

    def test_fast_movement(self) -> None:
        tracker = OddsMovementTracker()
        # +6 cents in 30 minutes = 12 cents/hour
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=30, price=56),
        ]
        velocity = tracker._compute_velocity(snapshots)
        assert velocity == pytest.approx(12.0, abs=0.1)

    def test_slow_movement(self) -> None:
        tracker = OddsMovementTracker()
        # +1 cent in 60 minutes = 1 cent/hour
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=60, price=51),
        ]
        velocity = tracker._compute_velocity(snapshots)
        assert velocity == pytest.approx(1.0, abs=0.1)

    def test_zero_movement(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=60, price=50),
        ]
        velocity = tracker._compute_velocity(snapshots)
        assert velocity == 0.0


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_empty_snapshots(self) -> None:
        tracker = OddsMovementTracker()
        signal = tracker.analyze([])
        assert signal.steam_move == 0.0
        assert signal.is_steam is False
        assert signal.sharp_direction == "none"
        assert signal.n_movements == 0

    def test_single_snapshot(self) -> None:
        tracker = OddsMovementTracker()
        signal = tracker.analyze([OddsSnapshot(timestamp_mins=0, price=50)])
        assert signal.steam_move == 0.0
        assert signal.is_steam is False
        assert signal.total_movement == 0.0

    def test_constant_price(self) -> None:
        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=i * 10, price=50) for i in range(10)
        ]
        signal = tracker.analyze(snapshots)
        assert signal.is_steam is False
        assert signal.total_movement == 0.0
        assert signal.movement_velocity == 0.0
        assert signal.n_movements == 0

    def test_extract_features_empty(self) -> None:
        tracker = OddsMovementTracker()
        features = tracker.extract_features([])
        assert features["odds_is_steam"] == 0.0
        assert features["odds_steam_move"] == 0.0

    def test_two_snapshots_below_window(self) -> None:
        """Two snapshots within min_time_window should not detect steam."""
        tracker = OddsMovementTracker(
            OddsMovementConfig(min_time_window_mins=30)
        )
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=20, price=55),  # big move but too fast
        ]
        signal = tracker.analyze(snapshots)
        assert signal.is_steam is False
