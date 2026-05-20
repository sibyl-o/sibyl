"""Integration tests for individual NFL feature extractors against devdb01.

Each test hits the real PostgreSQL database to verify SQL correctness
and data availability.
"""

from __future__ import annotations

import math

import pytest

from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.features.market_features import MarketFeatureExtractor
from sibyl.domains.nfl.features.opponent_features import OpponentFeatureExtractor
from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor
from sibyl.domains.nfl.features.qbr_features import QBRFeatureExtractor
from sibyl.domains.nfl.features.situational_features import SituationalFeatureExtractor
from sibyl.domains.nfl.features.tracking_features import TrackingFeatureExtractor

from .conftest import TEST_AWAY, TEST_HOME, TEST_SEASON, TEST_WEEK


@pytest.mark.integration
class TestDatabaseConnectivity:
    """Verify basic database connectivity and data availability."""

    def test_db_connection(self, db: NFLDatabase) -> None:
        """SELECT 1 returns (1,)."""
        result = db.fetch_one("SELECT 1")
        assert result == (1,)

    def test_games_table_has_data(self, db: NFLDatabase) -> None:
        """games table has rows for TEST_SEASON."""
        result = db.fetch_one("SELECT COUNT(*) FROM games WHERE season = %s", (TEST_SEASON,))
        assert result is not None
        assert result[0] > 0, f"No games found for {TEST_SEASON}"

    @pytest.mark.xfail(
        reason=(
            "Needs play-by-play (PBP) data in the `plays` table. F8's "
            "minimal seed loads games + rosters_weekly only — PBP via "
            "nflreadr::load_pbp is ~500K rows/season (+~10min CI). Follow-up "
            "to F8 if PBP-dependent feature coverage is worth the cost."
        ),
        strict=False,
    )
    def test_plays_table_has_data(self, db: NFLDatabase) -> None:
        """plays table has EPA data for TEST_SEASON."""
        result = db.fetch_one(
            """SELECT COUNT(*) FROM plays p
               JOIN games g ON p.game_id = g.game_id
               WHERE g.season = %s AND p.epa IS NOT NULL""",
            (TEST_SEASON,),
        )
        assert result is not None
        assert result[0] > 1000, f"Too few plays with EPA for {TEST_SEASON}"


@pytest.mark.integration
class TestPlayFeatures:
    """Integration tests for PlayFeatureExtractor."""

    def test_offensive_features(self, db: NFLDatabase) -> None:
        """extract_offensive returns >10 numeric features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_offensive(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert len(features) > 10
        for k, v in features.items():
            assert isinstance(v, (int, float)), f"{k} is {type(v)}"

    def test_defensive_features(self, db: NFLDatabase) -> None:
        """extract_defensive returns >10 numeric features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_defensive(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert len(features) > 10

    def test_turnover_luck(self, db: NFLDatabase) -> None:
        """extract_turnover_luck returns matchup-level features."""
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_turnover_luck(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        assert len(features) > 0

    def test_epa_values_in_range(self, db: NFLDatabase) -> None:
        """EPA features are in physically reasonable range [-10, 10].

        NFL EPA per play typically ranges from -4 to +4. Values outside
        [-10, 10] indicate a broken aggregation or missing WHERE clause.
        """
        extractor = PlayFeatureExtractor(db)
        features = extractor.extract_offensive(TEST_HOME, TEST_SEASON, TEST_WEEK)

        epa_keys = [k for k in features if "epa" in k.lower()]
        assert len(epa_keys) > 0, "No EPA features found"

        for key in epa_keys:
            val = features[key]
            if not math.isnan(val):
                assert -10.0 <= val <= 10.0, (
                    f"{key}={val} is outside reasonable EPA range [-10, 10]"
                )


@pytest.mark.integration
class TestTrackingFeatures:
    """Integration tests for TrackingFeatureExtractor."""

    def test_tracking_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features (may be NaN if no tracking data)."""
        extractor = TrackingFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0

    @pytest.mark.xfail(
        reason=(
            "Needs Next Gen Stats (nextgen_passing/rushing/receiving) "
            "tables populated. F8's minimal seed doesn't load NGS — "
            "nflreadr::load_nextgen_stats per season is ~50K rows. Test "
            "currently sees 0% variance because tables are empty (not "
            "the original session-9 bug). Extend seed if NGS-feature "
            "coverage is needed in CI."
        ),
        strict=False,
    )
    def test_ngs_not_constants(self, db: NFLDatabase) -> None:
        """Tracking features have variance across teams (not all same value).

        Catches the session-9 bug where NGS queries returned constants
        because player_id matching was wrong.
        """
        extractor = TrackingFeatureExtractor(db)
        features_home = extractor.extract(TEST_HOME, TEST_SEASON, TEST_WEEK)
        features_away = extractor.extract(TEST_AWAY, TEST_SEASON, TEST_WEEK)

        # Compare non-NaN values between the two teams
        differing = 0
        comparable = 0
        for key in features_home:
            h = features_home.get(key, float("nan"))
            a = features_away.get(key, float("nan"))
            if not math.isnan(h) and not math.isnan(a):
                comparable += 1
                if abs(h - a) > 1e-6:
                    differing += 1

        if comparable > 0:
            diff_rate = differing / comparable
            assert diff_rate > 0.2, (
                f"Only {diff_rate:.0%} of NGS features differ between "
                f"{TEST_HOME} and {TEST_AWAY} — likely returning constants"
            )


@pytest.mark.integration
class TestQBRFeatures:
    """Integration tests for QBRFeatureExtractor."""

    def test_qbr_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features (may be NaN if no QBR data)."""
        extractor = QBRFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0


@pytest.mark.integration
class TestOpponentFeatures:
    """Integration tests for OpponentFeatureExtractor."""

    def test_opponent_returns_60_plus_features(self, db: NFLDatabase) -> None:
        """extract returns ~60 features (7 DVOA + 15 SoV + 38 splits)."""
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        assert len(features) >= 60
        # Spot-check a split feature was computed (not default 0.0)
        non_zero = sum(1 for v in features.values() if v != 0.0 and v != 0)
        assert non_zero > 10, "Too many features stuck at 0.0 — SQL may be broken"

    def test_opponent_all_numeric(self, db: NFLDatabase) -> None:
        """All opponent features are numeric, no NaN."""
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        for k, v in features.items():
            assert isinstance(v, (int, float)), f"{k} is {type(v)}"
            assert not math.isnan(v), f"{k} is NaN"

    def test_dvoa_not_all_zeros(self, db: NFLDatabase) -> None:
        """DVOA adjustment features have variance (not all 0.0).

        If DVOA features are all zero, the opponent-quality adjustment
        has no effect on predictions — a silent regression.
        """
        extractor = OpponentFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        dvoa_keys = [k for k in features if "dvoa" in k.lower() or "adj" in k.lower()]
        if dvoa_keys:
            non_zero = sum(1 for k in dvoa_keys if features[k] != 0.0)
            assert non_zero > 0, (
                f"All {len(dvoa_keys)} DVOA/adjustment features are 0.0 — "
                "opponent-quality adjustment is broken"
            )


@pytest.mark.integration
class TestSituationalFeatures:
    """Integration tests for SituationalFeatureExtractor."""

    def test_situational_returns_features(self, db: NFLDatabase) -> None:
        """extract returns features for a matchup."""
        extractor = SituationalFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0


@pytest.mark.integration
class TestMarketFeatures:
    """Integration tests for MarketFeatureExtractor."""

    def test_market_returns_features(self, db: NFLDatabase) -> None:
        """extract returns market features (may be NaN if no odds data)."""
        extractor = MarketFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        assert isinstance(features, dict)
        assert len(features) > 0

    @pytest.mark.xfail(
        reason=(
            "Needs odds_history table populated (117K rows in production). "
            "F8's minimal seed doesn't load odds_history — the games table "
            "carries the closing line but per-snapshot history is loaded "
            "separately. Extend seed if market-feature coverage is needed."
        ),
        strict=False,
    )
    def test_odds_features_populated(self, db: NFLDatabase) -> None:
        """Market features return real values now that odds_history has 117K rows.

        Before the session-9 backfill, market features were mostly NaN.
        Now they should have actual spread/total/moneyline data.
        """
        extractor = MarketFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)

        # Count non-NaN market features
        non_nan = sum(
            1 for v in features.values() if isinstance(v, (int, float)) and not math.isnan(v)
        )
        total = len(features)

        assert non_nan > total * 0.5, (
            f"Only {non_nan}/{total} market features are non-NaN. "
            "odds_history may not be populated or JOIN is broken."
        )
