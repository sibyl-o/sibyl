"""Tests for MLB RollingFeatureExtractor.

Validates point-in-time rolling stats from per-game boxscore tables,
with emphasis on the data-leakage invariant: features for a given game
must only use data from games strictly *before* that game's date.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pandas as pd
import pytest

from sibyl.domains.mlb.features.rolling import RollingFeatureExtractor

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_pitching_row(
    game_id: int,
    season: int,
    game_date: date,
    player_id: int,
    team: str,
    is_starter: bool,
    ip: float = 6.0,
    hits_allowed: int = 5,
    runs_allowed: int = 3,
    earned_runs: int = 2,
    walks: int = 2,
    strikeouts: int = 6,
    hr_allowed: int = 1,
    pitches_thrown: int = 95,
) -> dict:
    return {
        "game_id": game_id,
        "season": season,
        "game_date": game_date,
        "player_id": player_id,
        "team": team,
        "is_starter": is_starter,
        "ip": ip,
        "hits_allowed": hits_allowed,
        "runs_allowed": runs_allowed,
        "earned_runs": earned_runs,
        "walks": walks,
        "strikeouts": strikeouts,
        "hr_allowed": hr_allowed,
        "pitches_thrown": pitches_thrown,
    }


def _make_batting_row(
    game_id: int,
    season: int,
    game_date: date,
    player_id: int,
    team: str,
    ab: int = 4,
    hits: int = 1,
    hr: int = 0,
    rbi: int = 0,
    bb: int = 0,
    so: int = 1,
    pa: int = 4,
) -> dict:
    return {
        "game_id": game_id,
        "season": season,
        "game_date": game_date,
        "player_id": player_id,
        "team": team,
        "ab": ab,
        "hits": hits,
        "hr": hr,
        "rbi": rbi,
        "bb": bb,
        "so": so,
        "pa": pa,
    }


@pytest.fixture()
def sample_game() -> dict:
    return {
        "game_id": 9999,
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "game_date": date(2025, 7, 1),
        "home_starter_id": 123,
        "away_starter_id": 789,
    }


@pytest.fixture()
def game_pitching_df() -> pd.DataFrame:
    """20 starter appearances for player 123 (NYY) and 789 (BOS),
    spread across June 2025.  All strictly before July 1."""
    rows: list[dict] = []
    for i in range(20):
        d = date(2025, 6, 1) + timedelta(days=i)
        rows.append(
            _make_pitching_row(
                game_id=1000 + i,
                season=2025,
                game_date=d,
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=2,
                hits_allowed=5,
                walks=2,
                strikeouts=6,
                pitches_thrown=90 + i,  # increasing trend
            )
        )
        rows.append(
            _make_pitching_row(
                game_id=1000 + i,
                season=2025,
                game_date=d,
                player_id=789,
                team="BOS",
                is_starter=True,
                ip=7.0,
                earned_runs=3,
                hits_allowed=6,
                walks=1,
                strikeouts=8,
                pitches_thrown=100,
            )
        )
        # A reliever for NYY — should NOT be included in starter rolling
        rows.append(
            _make_pitching_row(
                game_id=1000 + i,
                season=2025,
                game_date=d,
                player_id=456,
                team="NYY",
                is_starter=False,
                ip=2.0,
                earned_runs=5,
                walks=4,
                strikeouts=1,
                pitches_thrown=40,
            )
        )
    return pd.DataFrame(rows)


@pytest.fixture()
def game_batting_df() -> pd.DataFrame:
    """Per-game batting rows for NYY and BOS, 20 games in June."""
    rows: list[dict] = []
    for i in range(20):
        d = date(2025, 6, 1) + timedelta(days=i)
        gid = 1000 + i
        # 3 NYY batters per game
        for pid in [10, 11, 12]:
            rows.append(
                _make_batting_row(
                    game_id=gid,
                    season=2025,
                    game_date=d,
                    player_id=pid,
                    team="NYY",
                    ab=4,
                    hits=1,
                    hr=0,
                    bb=1,
                    so=1,
                    pa=5,
                )
            )
        # 3 BOS batters per game
        for pid in [20, 21, 22]:
            rows.append(
                _make_batting_row(
                    game_id=gid,
                    season=2025,
                    game_date=d,
                    player_id=pid,
                    team="BOS",
                    ab=4,
                    hits=2,
                    hr=1,
                    bb=0,
                    so=1,
                    pa=4,
                )
            )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 1. Basic extraction returns all 30 features
# ---------------------------------------------------------------------------


class TestBasicExtraction:
    def test_returns_all_30_features(self, sample_game, game_pitching_df, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, game_batting_df)
        assert len(features) == 32  # 30 rolling + 2 diffs = 32
        expected_names = set(ext._feature_names())
        assert set(features.keys()) == expected_names

    def test_all_feature_values_are_numeric(self, sample_game, game_pitching_df, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, game_batting_df)
        for name, val in features.items():
            assert isinstance(val, (int, float)), f"{name}={val} is not numeric"


# ---------------------------------------------------------------------------
# 2. Point-in-time filtering — future games excluded
# ---------------------------------------------------------------------------


class TestPointInTime:
    def test_future_games_excluded(self, sample_game):
        """A pitching row on the same date or after should not be included."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),  # before
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=0,
            ),
            _make_pitching_row(
                game_id=2,
                season=2025,
                game_date=date(2025, 7, 1),  # same date — must be excluded
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=18,  # terrible — if included, ERA spikes
            ),
            _make_pitching_row(
                game_id=3,
                season=2025,
                game_date=date(2025, 7, 5),  # after — must be excluded
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=18,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        # Only game_id=1 should be used → ERA = 0 * 9 / 6 = 0.0
        assert features["home_starter_era_14g"] == pytest.approx(0.0)

    def test_future_batting_excluded(self, sample_game):
        """Batting rows on or after game_date must not affect rolling stats."""
        rows = [
            _make_batting_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=10,
                team="NYY",
                ab=4,
                hits=4,
                hr=0,
                bb=0,
                so=0,
                pa=4,
            ),
            # Same date — should be excluded
            _make_batting_row(
                game_id=2,
                season=2025,
                game_date=date(2025, 7, 1),
                player_id=10,
                team="NYY",
                ab=4,
                hits=0,
                hr=0,
                bb=0,
                so=4,
                pa=4,
            ),
        ]
        bdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, bdf)
        # Only game_id=1: OBP = 4/4 = 1.0, SLG = 4/4 = 1.0, OPS = 2.0
        assert features["home_team_ops_14g"] == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# 3. Season-start NaN when insufficient history
# ---------------------------------------------------------------------------


class TestInsufficientHistory:
    def test_no_prior_games_returns_nan(self):
        """If game_date is before all boxscore dates, features should be NaN."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 3, 25),  # opening day
            "home_starter_id": 123,
            "away_starter_id": 789,
        }
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 3, 25),
                player_id=123,
                team="NYY",
                is_starter=True,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(game, pdf, None)
        # No games strictly before 3/25, so all starter features NaN
        assert math.isnan(features["home_starter_era_14g"])
        assert math.isnan(features["home_starter_rest_days"])

    def test_no_game_date_returns_all_nan(self):
        """Missing game_date → all NaN."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "home_starter_id": 123,
            "away_starter_id": 789,
        }
        ext = RollingFeatureExtractor()
        features = ext.extract(game, pd.DataFrame(), None)
        for val in features.values():
            assert math.isnan(val)


# ---------------------------------------------------------------------------
# 4. Starter ID matching (only is_starter=True)
# ---------------------------------------------------------------------------


class TestStarterFiltering:
    def test_reliever_rows_excluded(self, sample_game, game_pitching_df):
        """Reliever 456 should never appear in starter rolling stats."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, None)
        # Player 123: ip=6.0, earned_runs=2 per start
        # ERA = 2 * 9 / 6 = 3.0 (if reliever 456 leaked in, ERA would spike)
        assert features["home_starter_era_14g"] == pytest.approx(3.0)

    def test_only_correct_starter_id_used(self, sample_game, game_pitching_df):
        """Home starter features should only use player 123, not 789."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, None)
        # Player 123: walks=2, hits_allowed=5, ip=6 → WHIP = 7/6
        assert features["home_starter_whip_14g"] == pytest.approx(7.0 / 6.0)
        # Player 789: walks=1, hits_allowed=6, ip=7 → WHIP = 7/7 = 1.0
        assert features["away_starter_whip_14g"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 5. Multiple windows (14g vs 30g computed correctly)
# ---------------------------------------------------------------------------


class TestWindows:
    def test_14g_vs_30g_different_when_data_varies(self):
        """With different stats in early vs recent games, windows should differ."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 1),
            "home_starter_id": 123,
            "away_starter_id": 789,
        }
        rows: list[dict] = []
        # 30 starts: first 16 have ERA = 9.0 (bad), last 14 have ERA = 0.0 (good)
        for i in range(30):
            er = 6 if i < 16 else 0
            rows.append(
                _make_pitching_row(
                    game_id=i,
                    season=2025,
                    game_date=date(2025, 6, 1) + timedelta(days=i),
                    player_id=123,
                    team="NYY",
                    is_starter=True,
                    ip=6.0,
                    earned_runs=er,
                )
            )
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(game, pdf, None)

        # 14g window: all 0 earned_runs → ERA = 0.0
        assert features["home_starter_era_14g"] == pytest.approx(0.0)
        # 30g window: 16 * 6 = 96 ER, 30 * 6.0 = 180 IP → ERA = 96*9/180 = 4.8
        assert features["home_starter_era_30g"] == pytest.approx(96 * 9 / 180)
        assert features["home_starter_era_14g"] != features["home_starter_era_30g"]

    def test_window_caps_at_available_games(self, sample_game):
        """With only 5 starts, 14g and 30g should produce the same result."""
        rows = [
            _make_pitching_row(
                game_id=i,
                season=2025,
                game_date=date(2025, 6, 25) + timedelta(days=i),
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=2,
            )
            for i in range(5)
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert features["home_starter_era_14g"] == features["home_starter_era_30g"]


# ---------------------------------------------------------------------------
# 6. Rest days computation
# ---------------------------------------------------------------------------


class TestRestDays:
    def test_rest_days_basic(self, sample_game):
        """Rest days = game_date - last start date."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 25),
                player_id=123,
                team="NYY",
                is_starter=True,
            ),
            _make_pitching_row(
                game_id=2,
                season=2025,
                game_date=date(2025, 6, 20),
                player_id=123,
                team="NYY",
                is_starter=True,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        # Last start was June 25, game is July 1 → 6 days rest
        assert features["home_starter_rest_days"] == pytest.approx(6.0)

    def test_rest_days_ignores_reliever_appearances(self, sample_game):
        """Rest days should only count starts, not relief appearances."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 20),
                player_id=123,
                team="NYY",
                is_starter=True,
            ),
            _make_pitching_row(
                game_id=2,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=123,
                team="NYY",
                is_starter=False,  # relief
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        # Last START was June 20 → 11 days
        assert features["home_starter_rest_days"] == pytest.approx(11.0)


# ---------------------------------------------------------------------------
# 7. Pitch trend slope computation
# ---------------------------------------------------------------------------


class TestPitchTrend:
    def test_increasing_pitch_count_positive_slope(self, sample_game):
        """Monotonically increasing pitches → positive slope."""
        rows = [
            _make_pitching_row(
                game_id=i,
                season=2025,
                game_date=date(2025, 6, 20) + timedelta(days=i),
                player_id=123,
                team="NYY",
                is_starter=True,
                pitches_thrown=80 + i * 5,
            )
            for i in range(5)
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert features["home_starter_pitch_trend_5"] > 0

    def test_constant_pitches_zero_slope(self, sample_game):
        """Constant pitch counts → slope of 0."""
        rows = [
            _make_pitching_row(
                game_id=i,
                season=2025,
                game_date=date(2025, 6, 20) + timedelta(days=i),
                player_id=123,
                team="NYY",
                is_starter=True,
                pitches_thrown=95,
            )
            for i in range(5)
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert features["home_starter_pitch_trend_5"] == pytest.approx(0.0)

    def test_decreasing_pitches_negative_slope(self, sample_game):
        """Monotonically decreasing pitches → negative slope."""
        rows = [
            _make_pitching_row(
                game_id=i,
                season=2025,
                game_date=date(2025, 6, 20) + timedelta(days=i),
                player_id=123,
                team="NYY",
                is_starter=True,
                pitches_thrown=100 - i * 5,
            )
            for i in range(5)
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert features["home_starter_pitch_trend_5"] < 0

    def test_pitch_trend_nan_with_one_start(self, sample_game):
        """Slope requires >= 2 points; 1 start → NaN."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=123,
                team="NYY",
                is_starter=True,
                pitches_thrown=95,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert math.isnan(features["home_starter_pitch_trend_5"])

    def test_pitch_trend_exact_slope(self, sample_game):
        """Verify exact slope: [80, 85, 90, 95, 100] → slope = 5.0."""
        rows = [
            _make_pitching_row(
                game_id=i,
                season=2025,
                game_date=date(2025, 6, 20) + timedelta(days=i),
                player_id=123,
                team="NYY",
                is_starter=True,
                pitches_thrown=80 + i * 5,
            )
            for i in range(5)
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert features["home_starter_pitch_trend_5"] == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# 8. Team batting aggregation across players
# ---------------------------------------------------------------------------


class TestTeamBattingAgg:
    def test_multi_player_aggregation(self, sample_game, game_batting_df):
        """Team batting should sum across all players in a game."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # NYY per game: 3 players × (ab=4,hits=1,hr=0,bb=1,so=1,pa=5)
        # Totals per game: ab=12, hits=3, hr=0, bb=3, so=3, pa=15
        # 14 games: ab=168, hits=42, hr=0, bb=42, so=42, pa=210
        # OBP = (42 + 42) / 210 = 0.4, SLG = (42 + 0) / 168 = 0.25
        # OPS = 0.65
        assert features["home_team_ops_14g"] == pytest.approx(0.65, rel=1e-4)

    def test_different_teams_independent(self, sample_game, game_batting_df):
        """NYY and BOS should have different rolling stats."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # BOS per game: 3 players × (ab=4,hits=2,hr=1,bb=0,so=1,pa=4)
        # Totals per game: ab=12, hits=6, hr=3, bb=0, so=3, pa=12
        # 14 games: ab=168, hits=84, hr=42, bb=0, so=42, pa=168
        # OBP = (84 + 0) / 168 = 0.5, SLG = (84 + 42) / 168 = 0.75
        # OPS = 1.25
        assert features["away_team_ops_14g"] == pytest.approx(1.25, rel=1e-4)
        assert features["home_team_ops_14g"] != features["away_team_ops_14g"]


# ---------------------------------------------------------------------------
# 9. OPS rolling diff correctness
# ---------------------------------------------------------------------------


class TestDiffs:
    def test_ops_rolling_diff(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        expected = features["home_team_ops_14g"] - features["away_team_ops_14g"]
        assert features["ops_rolling_diff"] == pytest.approx(expected)

    def test_hr_rate_rolling_diff(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        expected = features["home_team_hr_rate_14g"] - features["away_team_hr_rate_14g"]
        assert features["hr_rate_rolling_diff"] == pytest.approx(expected)

    def test_diff_nan_when_one_side_missing(self):
        """If away team has no data, diffs should be NaN."""
        game = {
            "home_team": "NYY",
            "away_team": "XXX",
            "season": 2025,
            "game_date": date(2025, 7, 1),
            "home_starter_id": 123,
            "away_starter_id": 789,
        }
        rows = [
            _make_batting_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=10,
                team="NYY",
                ab=4,
                hits=1,
                hr=0,
                bb=1,
                so=1,
                pa=5,
            ),
        ]
        bdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(game, None, bdf)
        assert math.isnan(features["ops_rolling_diff"])
        assert math.isnan(features["hr_rate_rolling_diff"])


# ---------------------------------------------------------------------------
# 10. Empty DataFrame handling
# ---------------------------------------------------------------------------


class TestEmptyDataFrames:
    def test_empty_pitching_df(self, sample_game):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame(), None)
        for name in ext._feature_names():
            if "starter" in name:
                assert math.isnan(features[name]), f"{name} should be NaN"

    def test_empty_batting_df(self, sample_game):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, pd.DataFrame())
        for name in ext._feature_names():
            if "team" in name and "ops" in name:
                assert math.isnan(features[name]), f"{name} should be NaN"

    def test_both_none(self, sample_game):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, None)
        for val in features.values():
            assert math.isnan(val)

    def test_pitching_df_no_matching_player(self, sample_game):
        """Pitching DF has data but not for the starter IDs."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=999,
                team="NYY",
                is_starter=True,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert math.isnan(features["home_starter_era_14g"])


# ---------------------------------------------------------------------------
# 11. Missing starter ID → NaN features
# ---------------------------------------------------------------------------


class TestMissingStarterID:
    def test_none_home_starter_id(self):
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 1),
            "home_starter_id": None,
            "away_starter_id": 789,
        }
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=789,
                team="BOS",
                is_starter=True,
                ip=7.0,
                earned_runs=3,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(game, pdf, None)
        # Home starter features should be NaN
        assert math.isnan(features["home_starter_era_14g"])
        assert math.isnan(features["home_starter_whip_14g"])
        assert math.isnan(features["home_starter_rest_days"])
        # Away starter should be populated
        assert not math.isnan(features["away_starter_era_14g"])

    def test_missing_starter_key_entirely(self):
        """Game dict lacks home_starter_id key entirely."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 1),
            "away_starter_id": 789,
        }
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=789,
                team="BOS",
                is_starter=True,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(game, pdf, None)
        assert math.isnan(features["home_starter_era_14g"])


# ---------------------------------------------------------------------------
# 12. Single game history → still computes
# ---------------------------------------------------------------------------


class TestSingleGameHistory:
    def test_single_start_computes_era(self, sample_game):
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                earned_runs=3,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        # ERA = 3 * 9 / 6 = 4.5
        assert features["home_starter_era_14g"] == pytest.approx(4.5)

    def test_single_start_computes_whip(self, sample_game):
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=6.0,
                walks=2,
                hits_allowed=4,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        # WHIP = (2 + 4) / 6 = 1.0
        assert features["home_starter_whip_14g"] == pytest.approx(1.0)

    def test_single_batting_game_computes_ops(self, sample_game):
        rows = [
            _make_batting_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=10,
                team="NYY",
                ab=4,
                hits=2,
                hr=1,
                bb=1,
                so=0,
                pa=5,
            ),
        ]
        bdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, bdf)
        # OBP = (2 + 1) / 5 = 0.6, SLG = (2 + 1) / 4 = 0.75, OPS = 1.35
        assert features["home_team_ops_14g"] == pytest.approx(1.35)


# ---------------------------------------------------------------------------
# 13. _feature_names() returns correct count and no duplicates
# ---------------------------------------------------------------------------


class TestFeatureNames:
    def test_feature_count(self):
        ext = RollingFeatureExtractor()
        names = ext._feature_names()
        assert len(names) == 32

    def test_no_duplicates(self):
        ext = RollingFeatureExtractor()
        names = ext._feature_names()
        assert len(names) == len(set(names))

    def test_all_names_are_strings(self):
        ext = RollingFeatureExtractor()
        for name in ext._feature_names():
            assert isinstance(name, str)

    def test_feature_names_match_extract_keys(self, sample_game):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, None)
        assert set(ext._feature_names()) == set(features.keys())


# ---------------------------------------------------------------------------
# Additional edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_kbb_rate_computation(self, sample_game, game_pitching_df):
        """K-BB = (strikeouts - walks) / ip * 9."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, None)
        # Player 123: k=6, bb=2, ip=6 → K-BB/9 = (6-2)/6*9 = 6.0
        assert features["home_starter_kbb_14g"] == pytest.approx(6.0)
        # Player 789: k=8, bb=1, ip=7 → K-BB/9 = (8-1)/7*9 = 9.0
        assert features["away_starter_kbb_14g"] == pytest.approx(9.0)

    def test_ip_avg(self, sample_game, game_pitching_df):
        """Average IP over last 5 starts."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, game_pitching_df, None)
        # Player 123: all starts have ip=6.0
        assert features["home_starter_ip_avg_5"] == pytest.approx(6.0)
        # Player 789: all starts have ip=7.0
        assert features["away_starter_ip_avg_5"] == pytest.approx(7.0)

    def test_so_rate_rolling(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # NYY 14g: so=42, pa=210
        assert features["home_team_so_rate_14g"] == pytest.approx(42 / 210)

    def test_bb_rate_rolling(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # NYY 14g: bb=42, pa=210
        assert features["home_team_bb_rate_14g"] == pytest.approx(42 / 210)

    def test_iso_rolling(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # NYY 14g: hr=0, ab=168 → ISO = 0/168 = 0.0
        assert features["home_team_iso_14g"] == pytest.approx(0.0)
        # BOS 14g: hr=42, ab=168 → ISO = 42/168 = 0.25
        assert features["away_team_iso_14g"] == pytest.approx(0.25)

    def test_zero_ip_returns_nan(self, sample_game):
        """If total IP = 0, ERA/WHIP/K-BB should be NaN."""
        rows = [
            _make_pitching_row(
                game_id=1,
                season=2025,
                game_date=date(2025, 6, 28),
                player_id=123,
                team="NYY",
                is_starter=True,
                ip=0.0,
                earned_runs=0,
                walks=0,
                hits_allowed=0,
                strikeouts=0,
            ),
        ]
        pdf = pd.DataFrame(rows)
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, pdf, None)
        assert math.isnan(features["home_starter_era_14g"])
        assert math.isnan(features["home_starter_whip_14g"])
        assert math.isnan(features["home_starter_kbb_14g"])

    def test_ops_30g_uses_more_games(self, sample_game, game_batting_df):
        """30g window should use all 20 available games, 14g only last 14."""
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # With uniform data both windows yield the same result,
        # but both should be non-NaN
        assert not math.isnan(features["home_team_ops_14g"])
        assert not math.isnan(features["home_team_ops_30g"])

    def test_hr_rate_rolling(self, sample_game, game_batting_df):
        ext = RollingFeatureExtractor()
        features = ext.extract(sample_game, None, game_batting_df)
        # NYY 14g: hr=0, pa=210
        assert features["home_team_hr_rate_14g"] == pytest.approx(0.0)
        # BOS 14g: hr=42, pa=168
        assert features["away_team_hr_rate_14g"] == pytest.approx(42 / 168)

    # -----------------------------------------------------------------------
    # DataFrame caching (headroom hardening shipped with OPS #2845).
    # Contract: the cache stores the SOURCE DataFrame reference and serves
    # only on `df is cached_src` — never on a bare id() match, which is a
    # use-after-free hazard (source GC'd, CPython recycles the id for a new
    # DataFrame, stale derived copy silently served).
    # -----------------------------------------------------------------------

    def test_pitching_cache_populated_after_first_call(self, sample_game, game_pitching_df):
        """_pitch_cache is None before any call and populated after the first."""
        ext = RollingFeatureExtractor()
        assert ext._pitch_cache is None
        ext.extract(sample_game, game_pitching_df, None)
        assert ext._pitch_cache is not None
        cached_src, cached_pdf = ext._pitch_cache
        assert cached_src is game_pitching_df
        assert cached_pdf is not game_pitching_df
        assert "game_date" in cached_pdf.columns

    def test_batting_cache_populated_after_first_call(self, sample_game, game_batting_df):
        """_bat_cache is None before any call and populated after the first."""
        ext = RollingFeatureExtractor()
        assert ext._bat_cache is None
        ext.extract(sample_game, None, game_batting_df)
        assert ext._bat_cache is not None
        cached_src, cached_bdf = ext._bat_cache
        assert cached_src is game_batting_df
        assert cached_bdf is not game_batting_df

    def test_cache_reuse_gives_identical_features(
        self, sample_game, game_pitching_df, game_batting_df
    ):
        """Calling extract twice with the same DF objects gives identical results
        (cache reuse doesn't corrupt features)."""
        game2 = {
            **sample_game,
            "game_id": 9998,
            "game_date": date(2025, 7, 2),
        }
        ext = RollingFeatureExtractor()
        f1 = ext.extract(sample_game, game_pitching_df, game_batting_df)
        f2 = ext.extract(game2, game_pitching_df, game_batting_df)
        # Same pitching df reused — both should produce non-NaN ERA
        assert not math.isnan(f1["home_starter_era_14g"])
        assert not math.isnan(f2["home_starter_era_14g"])
        # Cache still pins the same source object after both calls
        assert ext._pitch_cache is not None
        assert ext._pitch_cache[0] is game_pitching_df

    def test_cache_invalidated_on_new_df_object(self, sample_game, game_pitching_df):
        """Passing a new (different) DataFrame object invalidates the cache."""
        ext = RollingFeatureExtractor()
        ext.extract(sample_game, game_pitching_df, None)
        assert ext._pitch_cache is not None

        # Build a second, distinct DataFrame object with the same content
        pdf2 = game_pitching_df.copy()
        assert pdf2 is not game_pitching_df
        ext.extract(sample_game, pdf2, None)

        # Cache must have been updated to point to the new object
        assert ext._pitch_cache[0] is pdf2  # type: ignore[index]
        assert ext._pitch_cache[0] is not game_pitching_df  # type: ignore[index]

    def test_spoofed_id_never_serves_stale_cache(self, sample_game):
        """A DIFFERENT DataFrame object must never be served the cached copy,
        even when the cache's recorded key matches its id() — the exact
        recycled-id hazard: source DF GC'd, CPython hands its id to a new
        DataFrame, and an id()-keyed cache silently serves stale features."""
        ext = RollingFeatureExtractor()
        df_good = pd.DataFrame(
            [
                _make_pitching_row(
                    game_id=1,
                    season=2025,
                    game_date=date(2025, 6, 28),
                    player_id=123,
                    team="NYY",
                    is_starter=True,
                    ip=6.0,
                    earned_runs=0,  # ERA 0.0 if (wrongly) served for df_new
                ),
            ]
        )
        ext.extract(sample_game, df_good, None)
        assert ext._pitch_cache is not None
        stale_derived = ext._pitch_cache[1]

        df_new = pd.DataFrame(
            [
                _make_pitching_row(
                    game_id=2,
                    season=2025,
                    game_date=date(2025, 6, 28),
                    player_id=123,
                    team="NYY",
                    is_starter=True,
                    ip=6.0,
                    earned_runs=12,  # ERA 18.0 — must be what df_new yields
                ),
            ]
        )
        # Spoof the id path: poison the cache so its key "matches" df_new the
        # way a recycled id would.  An identity-checked cache must reject this.
        ext._pitch_cache = (id(df_new), stale_derived)  # type: ignore[assignment]

        features = ext.extract(sample_game, df_new, None)
        assert features["home_starter_era_14g"] == pytest.approx(18.0)
        # And the cache must now pin df_new itself, not its id.
        assert ext._pitch_cache[0] is df_new

    def test_cache_holds_strong_ref_to_source(self, sample_game):
        """The cache must hold a strong reference to the source DataFrame so
        its id() can never be recycled while the cache entry is alive."""
        import gc
        import weakref

        ext = RollingFeatureExtractor()
        df = pd.DataFrame(
            [
                _make_pitching_row(
                    game_id=1,
                    season=2025,
                    game_date=date(2025, 6, 28),
                    player_id=123,
                    team="NYY",
                    is_starter=True,
                ),
            ]
        )
        ref = weakref.ref(df)
        ext.extract(sample_game, df, None)
        del df
        gc.collect()
        # Cache pins the source: still alive, and it IS the cached entry.
        assert ref() is not None
        assert ext._pitch_cache is not None
        assert ext._pitch_cache[0] is ref()

    def test_batting_cache_holds_strong_ref_to_source(self, sample_game):
        """Same strong-ref pin for the batting-side cache."""
        import gc
        import weakref

        ext = RollingFeatureExtractor()
        df = pd.DataFrame(
            [
                _make_batting_row(
                    game_id=1,
                    season=2025,
                    game_date=date(2025, 6, 28),
                    player_id=10,
                    team="NYY",
                ),
            ]
        )
        ref = weakref.ref(df)
        ext.extract(sample_game, None, df)
        del df
        gc.collect()
        assert ref() is not None
        assert ext._bat_cache is not None
        assert ext._bat_cache[0] is ref()
