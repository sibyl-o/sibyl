"""Tests for NHL xGoals momentum features."""

from __future__ import annotations

from datetime import date

import pandas as pd

from sibyl.domains.nhl.features.xgoals import (
    XGoalsCalculator,
    XGoalsConfig,
    _linear_slope,
    _parse_game_date,
)

# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------


def _make_games_df(rows: list[dict]) -> pd.DataFrame:
    """Build a synthetic games DataFrame from a list of row dicts."""
    cols = [
        "game_date",
        "home_team",
        "away_team",
        "home_shots",
        "away_shots",
        "home_score",
        "away_score",
    ]
    for row in rows:
        for c in cols:
            row.setdefault(c, 0)
    return pd.DataFrame(rows, columns=cols)


def _generate_season(
    team: str = "BOS",
    opponent: str = "TOR",
    n_games: int = 25,
    start_date: str = "2025-10-01",
) -> pd.DataFrame:
    """Generate a synthetic season of games with realistic stats."""
    dates = pd.date_range(start_date, periods=n_games, freq="3D")
    rows: list[dict] = []
    for i, d in enumerate(dates):
        is_home = i % 2 == 0
        home = team if is_home else opponent
        away = opponent if is_home else team
        rows.append(
            {
                "game_date": d.date(),
                "home_team": home,
                "away_team": away,
                "home_shots": 28 + (i % 7),
                "away_shots": 25 + (i % 5),
                "home_score": 2 + (i % 4),
                "away_score": 1 + (i % 3),
            }
        )
    return _make_games_df(rows)


# ===================================================================
# TestXGoalsConfig
# ===================================================================


class TestXGoalsConfig:
    def test_defaults(self):
        cfg = XGoalsConfig()
        assert cfg.windows == (5, 10, 20)
        assert cfg.danger_zone_weight == 2.0
        assert cfg.rebound_weight == 1.5

    def test_custom(self):
        cfg = XGoalsConfig(windows=(3, 7), danger_zone_weight=3.0, rebound_weight=2.0)
        assert cfg.windows == (3, 7)
        assert cfg.danger_zone_weight == 3.0
        assert cfg.rebound_weight == 2.0


# ===================================================================
# TestParseGameDate
# ===================================================================


class TestParseGameDate:
    def test_string_date(self):
        assert _parse_game_date({"game_date": "2025-01-15"}) == date(2025, 1, 15)

    def test_date_object(self):
        d = date(2025, 3, 10)
        assert _parse_game_date({"game_date": d}) is d

    def test_none(self):
        assert _parse_game_date({}) is None
        assert _parse_game_date({"game_date": None}) is None

    def test_invalid(self):
        assert _parse_game_date({"game_date": "not-a-date"}) is None


# ===================================================================
# TestLinearSlope
# ===================================================================


class TestLinearSlope:
    def test_positive_slope(self):
        slope = _linear_slope([1.0, 2.0, 3.0])
        assert slope is not None
        assert abs(slope - 1.0) < 1e-9

    def test_flat(self):
        slope = _linear_slope([5.0, 5.0, 5.0, 5.0])
        assert slope is not None
        assert abs(slope) < 1e-9

    def test_negative_slope(self):
        slope = _linear_slope([3.0, 2.0, 1.0])
        assert slope is not None
        assert abs(slope - (-1.0)) < 1e-9

    def test_insufficient_data(self):
        assert _linear_slope([]) is None
        assert _linear_slope([42.0]) is None


# ===================================================================
# TestComputeXG
# ===================================================================


class TestComputeXG:
    def setup_method(self):
        self.calc = XGoalsCalculator()

    def test_close_shot_high_xg(self):
        xg = self.calc.compute_xg(shot_distance=5, shot_angle=0)
        assert xg > 0.4

    def test_far_shot_low_xg(self):
        xg = self.calc.compute_xg(shot_distance=60, shot_angle=45)
        assert xg < 0.1

    def test_rebound_bonus(self):
        base = self.calc.compute_xg(shot_distance=10, shot_angle=10)
        rebound = self.calc.compute_xg(
            shot_distance=10,
            shot_angle=10,
            is_rebound=True,
        )
        assert rebound > base

    def test_rush_bonus(self):
        base = self.calc.compute_xg(shot_distance=15, shot_angle=5)
        rush = self.calc.compute_xg(
            shot_distance=15,
            shot_angle=5,
            is_rush=True,
        )
        assert rush > base

    def test_zero_distance(self):
        xg = self.calc.compute_xg(shot_distance=0, shot_angle=0)
        assert 0.0 <= xg <= 1.0

    def test_zero_angle(self):
        xg = self.calc.compute_xg(shot_distance=20, shot_angle=0)
        assert 0.0 <= xg <= 1.0

    def test_output_bounded(self):
        for dist in [0, 5, 20, 50, 100]:
            for angle in [0, 15, 45, 90]:
                xg = self.calc.compute_xg(shot_distance=dist, shot_angle=angle)
                assert 0.0 <= xg <= 1.0, f"xg={xg} for dist={dist}, angle={angle}"

    def test_shot_type_tip_higher_than_backhand(self):
        tip = self.calc.compute_xg(shot_distance=15, shot_angle=10, shot_type="tip")
        back = self.calc.compute_xg(
            shot_distance=15,
            shot_angle=10,
            shot_type="backhand",
        )
        assert tip > back


# ===================================================================
# TestRollingXGDifferential
# ===================================================================


class TestRollingXGDifferential:
    def setup_method(self):
        self.calc = XGoalsCalculator()

    def test_known_data(self):
        team = [3.0, 2.0, 4.0, 1.0, 5.0]
        opp = [2.0, 2.0, 2.0, 2.0, 2.0]
        result = self.calc.rolling_xg_differential(team, opp, 5)
        expected = sum(t - o for t, o in zip(team, opp)) / 5
        assert result is not None
        assert abs(result - expected) < 1e-9

    def test_window_larger_than_data(self):
        result = self.calc.rolling_xg_differential([1.0, 2.0], [1.0, 1.0], 5)
        assert result is None

    def test_single_game_window(self):
        result = self.calc.rolling_xg_differential([3.0], [1.0], 1)
        assert result is not None
        assert abs(result - 2.0) < 1e-9


# ===================================================================
# TestExtractFeatures
# ===================================================================


class TestExtractFeatures:
    def setup_method(self):
        self.calc = XGoalsCalculator()
        self.df = _generate_season("BOS", "TOR", n_games=25)

    def test_all_keys_present(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        expected_keys = {
            "xg_diff_5",
            "xg_diff_10",
            "xg_diff_20",
            "shot_quality_trend",
            "danger_zone_pct",
            "xg_overperformance",
        }
        assert set(features.keys()) == expected_keys

    def test_sufficient_data_produces_values(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["xg_diff_5"] is not None
        assert features["xg_diff_10"] is not None
        assert features["xg_diff_20"] is not None
        assert features["shot_quality_trend"] is not None
        assert features["danger_zone_pct"] is not None
        assert features["xg_overperformance"] is not None

    def test_insufficient_data_returns_none(self):
        small_df = _generate_season("BOS", "TOR", n_games=3)
        features = self.calc.extract_features(
            small_df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        # Windows of 5, 10, 20 all need more than 3 games.
        assert features["xg_diff_5"] is None
        assert features["xg_diff_10"] is None
        assert features["xg_diff_20"] is None

    def test_empty_df(self):
        empty = _make_games_df([])
        features = self.calc.extract_features(
            empty,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert all(v is None for v in features.values())

    def test_none_df(self):
        features = self.calc.extract_features(
            None,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert all(v is None for v in features.values())

    def test_danger_zone_pct_positive(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        pct = features["danger_zone_pct"]
        assert pct is not None
        assert pct > 0

    def test_custom_windows(self):
        calc = XGoalsCalculator(config=XGoalsConfig(windows=(3, 7)))
        features = calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert "xg_diff_3" in features
        assert "xg_diff_7" in features
        assert "xg_diff_5" not in features

    def test_target_date_filters_future(self):
        # Use a target_date that only includes the first few games.
        early = date(2025, 10, 10)
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=early,
        )
        # Only ~3 games before Oct 10 → xg_diff_5 should be None.
        assert features["xg_diff_5"] is None
