"""Integration tests for temporal safety (no future data leakage).

Validates that feature extractors and trainer queries use strict temporal
boundaries — features for week N must not include week N or later data.
"""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.features.opponent_features import OpponentFeatureExtractor
from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor
from sibyl.domains.nfl.features.tracking_features import TrackingFeatureExtractor

from .conftest import TEST_AWAY, TEST_HOME, TEST_SEASON, TEST_WEEK


@pytest.mark.integration
class TestTemporalSafety:
    """Verify feature extractors never use current or future week data."""

    @pytest.mark.xfail(
        reason=(
            "Needs play-by-play data in the `plays` table — F8's minimal seed "
            "loads games + rosters_weekly only. PlayFeatureExtractor returns "
            "empty game_ids when plays is empty, vacuously satisfying the "
            "'no future leakage' check but failing the precondition assertions. "
            "Extend ci_seed_nfl_minimal.R with nflreadr::load_pbp if PBP "
            "feature coverage matters in CI."
        ),
        strict=False,
    )
    def test_play_features_exclude_current_week(self, db: NFLDatabase) -> None:
        """PlayFeatureExtractor._get_recent_game_ids excludes target week.

        Get game_ids the extractor would use for week 10, then verify
        none of them are from week 10 or later.
        """
        extractor = PlayFeatureExtractor(db)
        game_ids = extractor._get_recent_game_ids(
            TEST_HOME,
            TEST_SEASON,
            TEST_WEEK,
        )
        assert len(game_ids) > 0, "No recent game_ids found — can't test"

        # Independently check that none of these game_ids are from week >= TEST_WEEK
        if not game_ids:
            return
        placeholders = ",".join(["%s"] * len(game_ids))
        result = db.fetch_one(
            f"""
            SELECT COUNT(*) FROM games
            WHERE game_id IN ({placeholders})
              AND season = %s
              AND week >= %s
            """,
            (*game_ids, TEST_SEASON, TEST_WEEK),
        )
        assert result is not None
        assert result[0] == 0, (
            f"Found {result[0]} game_ids from week >= {TEST_WEEK} in "
            f"play features — temporal leakage!"
        )

    @pytest.mark.xfail(
        reason=(
            "Needs play-by-play data in the `plays` table — F8's minimal seed "
            "loads games + rosters_weekly only. Opponent DVOA queries return "
            "no rows. Extend ci_seed_nfl_minimal.R with nflreadr::load_pbp."
        ),
        strict=False,
    )
    def test_opponent_features_exclude_future(self, db: NFLDatabase) -> None:
        """OpponentFeatureExtractor uses only past data for DVOA/SoV.

        Extract opponent features, then verify the SQL queries use
        strict temporal boundaries by checking game counts.
        """
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(
            TEST_HOME,
            TEST_AWAY,
            TEST_SEASON,
            TEST_WEEK,
        )
        # Opponent features rely on the same _get_recent_game_ids pattern
        # but also compute DVOA adjustments across the season.
        # The key check: games used for strength-of-victory should all be < TEST_WEEK.
        assert len(features) > 0, "No opponent features extracted"

        # Verify via direct query: count games the home team has played
        # in TEST_SEASON at week < TEST_WEEK vs >= TEST_WEEK
        result = db.fetch_one(
            """
            SELECT COUNT(*) FROM games
            WHERE (home_team = %s OR away_team = %s)
              AND season = %s
              AND week < %s
              AND game_type = 'REG'
            """,
            (TEST_HOME, TEST_HOME, TEST_SEASON, TEST_WEEK),
        )
        assert result is not None
        past_games = result[0]
        assert past_games > 0, "No past games for temporal validation"

        # Extracting features for week 10 should only use data from weeks 1-9
        # The features themselves being non-default confirms SQL executed
        non_zero = sum(1 for v in features.values() if v != 0.0)
        assert non_zero > 5, "Most opponent features are 0.0 — SQL may have wrong temporal filter"

    @pytest.mark.xfail(
        reason=(
            "F8's minimal NFL seed loads only season 2024 — test queries "
            "[2022, 2023, 2024] and asserts all three present. Extend seed "
            "to multi-season via `--season` repeating, or accept np.int64 "
            "single-season for CI parity. Same root as the F10 NFL data "
            "xfails (matched pattern, just missed in F10's pass)."
        ),
        strict=False,
    )
    def test_trainer_query_respects_val_season(self, db: NFLDatabase) -> None:
        """_query_completed_games with specific seasons returns only those seasons.

        Verify that querying [2022, 2023, 2024] doesn't include 2025+ games.
        """
        from sibyl.domains.nfl.trainer import NFLModelTrainer

        trainer = NFLModelTrainer(db)
        seasons = [2022, 2023, 2024]
        df = trainer._query_completed_games(seasons)

        if df.empty:
            pytest.skip("No completed games found for 2022-2024")

        max_season = int(df["season"].max())
        assert max_season <= 2024, (
            f"Trainer query returned season {max_season} — should only include {seasons}"
        )

        min_season = int(df["season"].min())
        assert min_season >= 2022, (
            f"Trainer query returned season {min_season} — should only include {seasons}"
        )

        # Verify all seasons are represented
        actual_seasons = set(df["season"].unique())
        assert actual_seasons == {2022, 2023, 2024}, (
            f"Expected seasons {{2022, 2023, 2024}}, got {actual_seasons}"
        )

    def test_tracking_features_temporal(self, db: NFLDatabase) -> None:
        """TrackingFeatureExtractor._build_lookback uses strict < week.

        The lookback window should contain only weeks before the target.
        """
        extractor = TrackingFeatureExtractor(db)
        lookback = extractor._build_lookback(TEST_SEASON, TEST_WEEK)

        if not lookback:
            pytest.skip("No NGS lookback data available")

        for season, week in lookback:
            if season == TEST_SEASON:
                assert week < TEST_WEEK, (
                    f"Lookback includes (season={season}, week={week}) "
                    f"which is >= target week {TEST_WEEK} — temporal leakage!"
                )
            # Seasons before TEST_SEASON are always valid
