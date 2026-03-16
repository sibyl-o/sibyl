"""Tests for NHL skill-adjusted expected goals features."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.skill_xgoals import (
    SkillAdjustedXG,
    SkillXGoalsCalculator,
    SkillXGoalsConfig,
)

# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------


def _make_team_df(rows: list[dict]) -> pd.DataFrame:
    """Build a synthetic team-level games DataFrame."""
    cols = [
        "team",
        "game_date",
        "goals_for",
        "goals_against",
        "shots_for",
        "shots_against",
    ]
    for row in rows:
        for c in cols:
            row.setdefault(c, 0)
    return pd.DataFrame(rows)


def _generate_season(
    team: str = "BOS",
    n_games: int = 25,
    start_date: str = "2025-10-01",
    *,
    include_xg: bool = False,
) -> pd.DataFrame:
    """Generate a synthetic season of games with realistic stats."""
    dates = pd.date_range(start_date, periods=n_games, freq="3D")
    rows: list[dict] = []
    for i, d in enumerate(dates):
        row = {
            "team": team,
            "game_date": d.date(),
            "goals_for": 2 + (i % 4),
            "goals_against": 2 + (i % 3),
            "shots_for": 28 + (i % 7),
            "shots_against": 26 + (i % 5),
        }
        if include_xg:
            # Slightly higher xg_for than shot-based estimate
            row["xg_for"] = row["shots_for"] * 0.10
        rows.append(row)
    return pd.DataFrame(rows)


# ===================================================================
# TestSkillXGoalsConfig
# ===================================================================


class TestSkillXGoalsConfig:
    def test_defaults(self):
        cfg = SkillXGoalsConfig()
        assert cfg.windows == (5, 10, 20)
        assert cfg.league_avg_save_pct == 0.907
        assert cfg.league_avg_shooting_pct == 0.092
        assert cfg.skill_regression_games == 30

    def test_custom(self):
        cfg = SkillXGoalsConfig(
            windows=(3, 7),
            league_avg_save_pct=0.910,
            league_avg_shooting_pct=0.090,
            skill_regression_games=20,
        )
        assert cfg.windows == (3, 7)
        assert cfg.league_avg_save_pct == 0.910
        assert cfg.skill_regression_games == 20

    def test_frozen(self):
        cfg = SkillXGoalsConfig()
        with pytest.raises(AttributeError):
            cfg.windows = (3, 7)  # type: ignore[misc]


# ===================================================================
# TestSkillAdjustedXGDataclass
# ===================================================================


class TestSkillAdjustedXGDataclass:
    def test_fields(self):
        result = SkillAdjustedXG(
            raw_xg_diff=0.5,
            offensive_skill=0.01,
            defensive_skill=0.02,
            goalie_skill=0.03,
            adjusted_xg_diff=0.56,
            confidence=0.8,
        )
        assert result.raw_xg_diff == 0.5
        assert result.offensive_skill == 0.01
        assert result.defensive_skill == 0.02
        assert result.goalie_skill == 0.03
        assert result.adjusted_xg_diff == 0.56
        assert result.confidence == 0.8

    def test_mutable(self):
        result = SkillAdjustedXG(
            raw_xg_diff=0.0,
            offensive_skill=0.0,
            defensive_skill=0.0,
            goalie_skill=0.0,
            adjusted_xg_diff=0.0,
            confidence=0.0,
        )
        result.confidence = 1.0
        assert result.confidence == 1.0


# ===================================================================
# TestOffensiveSkillFactor
# ===================================================================


class TestOffensiveSkillFactor:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()

    def test_above_average(self):
        # Team shoots 12% vs 9.2% league avg
        factor = self.calc.offensive_skill_factor(0.12, n_games=30)
        assert factor > 0.0
        # With 30 games and regression_games=30: regression = 30/60 = 0.5
        expected = (0.12 - 0.092) * (30 / 60)
        assert abs(factor - expected) < 1e-9

    def test_below_average(self):
        factor = self.calc.offensive_skill_factor(0.07, n_games=30)
        assert factor < 0.0

    def test_regression_small_sample(self):
        # Few games → heavily regressed toward 0
        small = self.calc.offensive_skill_factor(0.15, n_games=3)
        large = self.calc.offensive_skill_factor(0.15, n_games=60)
        assert abs(small) < abs(large)

    def test_zero_games(self):
        assert self.calc.offensive_skill_factor(0.15, n_games=0) == 0.0


# ===================================================================
# TestDefensiveSkillFactor
# ===================================================================


class TestDefensiveSkillFactor:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()

    def test_good_defense(self):
        # xGA=50, actual GA=40 → team is better than expected
        factor = self.calc.defensive_skill_factor(
            goals_against=40,
            xga=50,
            n_games=20,
        )
        assert factor > 0.0

    def test_bad_defense(self):
        # xGA=40, actual GA=50 → team is worse than expected
        factor = self.calc.defensive_skill_factor(
            goals_against=50,
            xga=40,
            n_games=20,
        )
        assert factor < 0.0

    def test_zero_games(self):
        assert self.calc.defensive_skill_factor(30, 30, n_games=0) == 0.0

    def test_regression(self):
        # Same per-game rate (GA=2/game, xGA=2.5/game) — more games → less regressed
        small = self.calc.defensive_skill_factor(
            goals_against=10,
            xga=12.5,
            n_games=5,
        )
        large = self.calc.defensive_skill_factor(
            goals_against=120,
            xga=150,
            n_games=60,
        )
        assert abs(small) < abs(large)


# ===================================================================
# TestGoalieGSAA
# ===================================================================


class TestGoalieGSAA:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()

    def test_above_average_goalie(self):
        # 500 shots, 470 saves (94% save rate) vs 90.7% avg
        gsaa = self.calc.goalie_gsaa(saves=470, shots_against=500, n_games=20)
        # Expected saves = 500 * 0.907 = 453.5
        # GSAA/game = (470 - 453.5)/20 = 0.825
        # Regression: 0.825 * 20/50 = 0.33
        assert gsaa > 0.0

    def test_below_average_goalie(self):
        # 500 shots, 440 saves (88% save rate) vs 90.7% avg
        gsaa = self.calc.goalie_gsaa(saves=440, shots_against=500, n_games=20)
        assert gsaa < 0.0

    def test_regression(self):
        # Same per-game rate (saves=23.5/game, SA=25/game) — more games → less regressed
        small = self.calc.goalie_gsaa(saves=70, shots_against=75, n_games=3)
        large = self.calc.goalie_gsaa(saves=1410, shots_against=1500, n_games=60)
        # Per-game GSAA is the same, but regression differs
        assert abs(small) < abs(large)

    def test_zero_shots(self):
        assert self.calc.goalie_gsaa(saves=0, shots_against=0, n_games=10) == 0.0

    def test_zero_games(self):
        assert self.calc.goalie_gsaa(saves=100, shots_against=110, n_games=0) == 0.0


# ===================================================================
# TestAdjustXG
# ===================================================================


class TestAdjustXG:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()

    def test_combines_all_factors(self):
        result = self.calc.adjust_xg(
            raw_xg_diff=0.5,
            off_skill=0.1,
            def_skill=0.05,
            goalie_skill=0.02,
        )
        assert abs(result - 0.67) < 1e-9

    def test_negative_factors(self):
        result = self.calc.adjust_xg(
            raw_xg_diff=0.5,
            off_skill=-0.1,
            def_skill=-0.05,
            goalie_skill=-0.02,
        )
        assert abs(result - 0.33) < 1e-9

    def test_all_zero(self):
        result = self.calc.adjust_xg(0.0, 0.0, 0.0, 0.0)
        assert result == 0.0


# ===================================================================
# TestConfidence
# ===================================================================


class TestConfidence:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()  # regression_games=30

    def test_low_sample(self):
        # 10 games → 10/60 ≈ 0.167
        conf = self.calc.confidence(10)
        assert abs(conf - 10 / 60) < 1e-9

    def test_high_sample(self):
        # 60 games → 60/60 = 1.0
        conf = self.calc.confidence(60)
        assert conf == 1.0

    def test_capped_at_one(self):
        conf = self.calc.confidence(120)
        assert conf == 1.0

    def test_zero_games(self):
        assert self.calc.confidence(0) == 0.0


# ===================================================================
# TestExtractFeatures
# ===================================================================


class TestExtractFeatures:
    def setup_method(self):
        self.calc = SkillXGoalsCalculator()
        self.df = _generate_season("BOS", n_games=25)

    def test_all_keys_present(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        expected_keys = set()
        for w in (5, 10, 20):
            expected_keys |= {
                f"skill_xg_diff_{w}",
                f"off_skill_{w}",
                f"def_skill_{w}",
                f"goalie_gsaa_{w}",
                f"skill_confidence_{w}",
            }
        assert set(features.keys()) == expected_keys

    def test_sufficient_data_produces_values(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["skill_xg_diff_5"] is not None
        assert features["skill_xg_diff_10"] is not None
        assert features["skill_xg_diff_20"] is not None
        assert features["off_skill_5"] is not None
        assert features["goalie_gsaa_10"] is not None
        assert features["skill_confidence_20"] is not None

    def test_insufficient_data_returns_none(self):
        small_df = _generate_season("BOS", n_games=3)
        features = self.calc.extract_features(
            small_df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["skill_xg_diff_5"] is None
        assert features["skill_xg_diff_10"] is None
        assert features["skill_xg_diff_20"] is None

    def test_empty_df(self):
        empty = _make_team_df([])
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

    def test_unknown_team_returns_none(self):
        features = self.calc.extract_features(
            self.df,
            "NYR",
            target_date=date(2026, 1, 1),
        )
        assert all(v is None for v in features.values())

    def test_target_date_filters_future(self):
        # Only ~3 games before Oct 10
        early = date(2025, 10, 10)
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=early,
        )
        assert features["skill_xg_diff_5"] is None

    def test_custom_windows(self):
        calc = SkillXGoalsCalculator(config=SkillXGoalsConfig(windows=(3, 7)))
        features = calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert "skill_xg_diff_3" in features
        assert "skill_xg_diff_7" in features
        assert "skill_xg_diff_5" not in features

    def test_with_xg_for_column(self):
        df_xg = _generate_season("BOS", n_games=25, include_xg=True)
        features = self.calc.extract_features(
            df_xg,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["skill_xg_diff_5"] is not None

    def test_without_xg_for_column(self):
        # Default df has no xg_for — should estimate from shots
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["skill_xg_diff_5"] is not None

    def test_different_windows_produce_different_results(self):
        features = self.calc.extract_features(
            self.df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        # Different window sizes should generally produce different values
        v5 = features["skill_xg_diff_5"]
        v10 = features["skill_xg_diff_10"]
        v20 = features["skill_xg_diff_20"]
        assert v5 is not None and v10 is not None and v20 is not None
        # At least two of three should differ (pattern varies by window)
        values = {v5, v10, v20}
        assert len(values) >= 2

    def test_single_game(self):
        single = _generate_season("BOS", n_games=1)
        calc = SkillXGoalsCalculator(config=SkillXGoalsConfig(windows=(1,)))
        features = calc.extract_features(
            single,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        assert features["skill_xg_diff_1"] is not None
        assert features["skill_confidence_1"] is not None
        # Confidence with 1 game: 1 / (2*30) ≈ 0.0167
        assert features["skill_confidence_1"] < 0.05

    def test_zero_shots_game(self):
        """A game with zero shots should not cause division errors."""
        df = _make_team_df(
            [
                {
                    "team": "BOS",
                    "game_date": "2025-10-01",
                    "goals_for": 0,
                    "goals_against": 0,
                    "shots_for": 0,
                    "shots_against": 0,
                }
            ]
        )
        calc = SkillXGoalsCalculator(config=SkillXGoalsConfig(windows=(1,)))
        features = calc.extract_features(
            df,
            "BOS",
            target_date=date(2026, 1, 1),
        )
        # Should produce values without crashing
        assert features["skill_xg_diff_1"] is not None
        assert features["goalie_gsaa_1"] is not None
