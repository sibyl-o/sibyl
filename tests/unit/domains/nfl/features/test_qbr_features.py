"""Tests for QBR feature extraction (ESPN QBR + ANY/A computation)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features.qbr_features import QBRFeatureExtractor


@pytest.fixture
def mock_db():
    """Mock NFLDatabase with fetch_all and fetch_one."""
    db = MagicMock()
    return db


# ============================================================
# Expected feature keys
# ============================================================


class TestFeatureKeys:
    """Validate feature extraction returns expected keys."""

    def test_expected_feature_count(self, mock_db):
        """QBRFeatureExtractor returns ~18 features."""
        # Mock qualified QB
        mock_db.fetch_one.return_value = ("00-0012345", "Patrick Mahomes", 75.5, 10)

        # Mock rolling features (4-week)
        mock_db.fetch_all.side_effect = [
            # Rolling QBR data (4 games)
            [(2024, 9, 78.2, 15.3, True), (2024, 8, 72.1, 10.5, True),
             (2024, 7, 75.0, 12.0, True), (2024, 6, 80.0, 18.0, True)],
            # Component data (4 games)
            [(2024, 9, 75.0, 60.0, 45.0), (2024, 8, 70.0, 55.0, 50.0),
             (2024, 7, 72.0, 58.0, 48.0), (2024, 6, 78.0, 62.0, 46.0)],
            # QBR for consistency (4 games)
            [(78.2,), (72.1,), (75.0,), (80.0,)],
        ]

        # Mock season-to-date features
        mock_db.fetch_one.side_effect = [
            # Starting QB
            ("00-0012345", "Patrick Mahomes", 75.5, 10),
            # Season QBR averages
            {"season_qbr_avg": 75.0, "season_pts_added_avg": 14.0},
            # Component averages
            {"pass_component_avg": 73.0, "run_component_avg": 59.0, "sack_component_avg": 47.0},
            # Qualified check
            (True,),
            # ANY/A data
            (2450, 18, 6, 120, 285, 22),
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="KC", season=2024, week=10)

        # Expect ~18 features
        assert len(features) >= 18
        assert len(features) <= 20  # Allow slight variation

        # Check key features exist
        expected_keys = {
            "qbr_4wk_avg", "qbr_pts_added_4wk", "qbr_season_avg", "qbr_season_pts_added",
            "qbr_pass_component_4wk", "qbr_run_component_4wk", "qbr_sack_component_4wk",
            "qbr_consistency", "qb_any_a_4wk", "qb_qualified",
        }
        assert expected_keys.issubset(features.keys())


# ============================================================
# ANY/A computation correctness
# ============================================================


class TestANYAComputation:
    """Validate ANY/A computation: (pass_yds + 20*TD - 45*INT - sack_yds) / (att + sacks)."""

    def test_any_a_formula(self, mock_db):
        """ANY/A computed correctly from play-by-play data."""
        # Mock starting QB
        mock_db.fetch_one.side_effect = [
            ("00-0012345", "QB Name", 70.0, 9),
            # Season QBR (not used in ANY/A test)
            {"season_qbr_avg": 70.0, "season_pts_added_avg": 10.0},
            # Component averages (not used)
            {"pass_component_avg": 65.0, "run_component_avg": 55.0, "sack_component_avg": 50.0},
            # Qualified
            (True,),
            # ANY/A data: (pass_yds=1000, pass_td=10, int=5, sack_yds=50, att=300, sacks=20)
            (1000, 10, 5, 50, 300, 20),
        ]

        # Mock rolling features
        mock_db.fetch_all.side_effect = [
            [(2024, 9, 70.0, 10.0, True)] * 4,  # Rolling QBR
            [(2024, 9, 65.0, 55.0, 50.0)] * 4,  # Components
            [(70.0,)] * 4,  # Consistency
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="KC", season=2024, week=10)

        # Expected: (1000 + 20*10 - 45*5 - 50) / (300 + 20)
        #         = (1000 + 200 - 225 - 50) / 320
        #         = 925 / 320 = 2.890625
        expected_any_a = (1000 + 20 * 10 - 45 * 5 - 50) / (300 + 20)
        assert features["qb_any_a_4wk"] == pytest.approx(expected_any_a, abs=0.01)

    def test_any_a_zero_attempts(self, mock_db):
        """ANY/A returns default when no attempts (division by zero)."""
        mock_db.fetch_one.side_effect = [
            ("00-0012345", "QB", 50.0, 5),
            {"season_qbr_avg": 50.0, "season_pts_added_avg": 0.0},
            {"pass_component_avg": 50.0, "run_component_avg": 50.0, "sack_component_avg": 50.0},
            (True,),
            # Zero attempts + sacks → division by zero
            (500, 5, 2, 30, 0, 0),
        ]
        mock_db.fetch_all.side_effect = [
            [(2024, 9, 50.0, 0.0, True)] * 4,
            [(2024, 9, 50.0, 50.0, 50.0)] * 4,
            [(50.0,)] * 4,
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="LAR", season=2024, week=5)

        # Should return default ANY/A (6.0)
        assert features["qb_any_a_4wk"] == 6.0


# ============================================================
# No qualified QB fallback
# ============================================================


class TestNoQualifiedQB:
    """Handle teams with no qualified QB (backups, early season)."""

    def test_no_qb_returns_league_averages(self, mock_db):
        """No QB data → return league-average defaults."""
        # Mock no qualified QB found
        mock_db.fetch_one.return_value = None

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="CLE", season=2024, week=2)

        # All features should be league-average defaults
        assert features["qbr_4wk_avg"] == 50.0
        assert features["qbr_pts_added_4wk"] == 0.0
        assert features["qbr_season_avg"] == 50.0
        assert features["qbr_season_pts_added"] == 0.0
        assert features["qbr_pass_component_4wk"] == 50.0
        assert features["qbr_run_component_4wk"] == 50.0
        assert features["qbr_sack_component_4wk"] == 50.0
        assert features["qbr_consistency"] == 0.50
        assert features["qb_any_a_4wk"] == 6.0
        assert features["qb_qualified"] is False

    def test_backup_qb_unqualified(self, mock_db):
        """Backup QB with <20 dropbacks → qb_qualified=False."""
        # Mock unqualified backup QB
        mock_db.fetch_one.side_effect = [
            ("00-0099999", "Backup QB", 45.0, 3),
            {"season_qbr_avg": 45.0, "season_pts_added_avg": -2.0},
            {"pass_component_avg": 45.0, "run_component_avg": 50.0, "sack_component_avg": 55.0},
            (False,),  # Not qualified
            (200, 1, 3, 40, 50, 5),
        ]
        mock_db.fetch_all.side_effect = [
            [(2024, 9, 45.0, -2.0, False)] * 2,  # Only 2 games
            [(2024, 9, 45.0, 50.0, 55.0)] * 2,
            [(45.0,)] * 2,
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="NYJ", season=2024, week=10)

        assert features["qb_qualified"] is False


# ============================================================
# QBR consistency computation
# ============================================================


class TestQBRConsistency:
    """Consistency metric: 1 / (1 + std(QBR))."""

    def test_perfect_consistency(self, mock_db):
        """All QBR values identical → consistency ≈ 1.0."""
        mock_db.fetch_one.side_effect = [
            ("00-0012345", "QB", 70.0, 10),
            {"season_qbr_avg": 70.0, "season_pts_added_avg": 10.0},
            {"pass_component_avg": 65.0, "run_component_avg": 55.0, "sack_component_avg": 50.0},
            (True,),
            (1000, 10, 5, 50, 300, 20),
        ]
        # All QBR values are 70.0 → std = 0 → consistency = 1/(1+0) = 1.0
        mock_db.fetch_all.side_effect = [
            [(2024, i, 70.0, 10.0, True) for i in range(6, 10)],  # 4 games, all 70.0
            [(2024, i, 65.0, 55.0, 50.0) for i in range(6, 10)],
            [(70.0,)] * 4,  # Consistency calculation
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="KC", season=2024, week=10)

        # std([70, 70, 70, 70]) = 0 → 1 / (1 + 0) = 1.0
        assert features["qbr_consistency"] == pytest.approx(1.0, abs=0.01)

    def test_high_variance_consistency(self, mock_db):
        """Volatile QB (boom/bust) → low consistency."""
        mock_db.fetch_one.side_effect = [
            ("00-0012345", "Volatile QB", 60.0, 8),
            {"season_qbr_avg": 60.0, "season_pts_added_avg": 5.0},
            {"pass_component_avg": 60.0, "run_component_avg": 50.0, "sack_component_avg": 50.0},
            (True,),
            (900, 8, 7, 60, 280, 18),
        ]
        # QBR values: 90, 30, 80, 40 → high std
        qbr_values = [90.0, 30.0, 80.0, 40.0]
        mock_db.fetch_all.side_effect = [
            [(2024, i, qbr_values[i - 6], 5.0, True) for i in range(6, 10)],
            [(2024, i, 60.0, 50.0, 50.0) for i in range(6, 10)],
            [(val,) for val in qbr_values],  # For consistency calc
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="TB", season=2024, week=10)

        # std([90, 30, 80, 40]) ≈ 26.5 → 1 / (1 + 26.5) ≈ 0.036
        import numpy as np
        expected_std = np.std(qbr_values)
        expected_consistency = 1.0 / (1.0 + expected_std)
        assert features["qbr_consistency"] == pytest.approx(expected_consistency, abs=0.01)

    def test_single_game_consistency(self, mock_db):
        """Only 1 game → return default consistency (can't compute std)."""
        mock_db.fetch_one.side_effect = [
            ("00-0012345", "Rookie QB", 55.0, 2),
            {"season_qbr_avg": 55.0, "season_pts_added_avg": 1.0},
            {"pass_component_avg": 55.0, "run_component_avg": 50.0, "sack_component_avg": 50.0},
            (True,),
            (300, 2, 1, 20, 80, 5),
        ]
        mock_db.fetch_all.side_effect = [
            [(2024, 2, 55.0, 1.0, True)],  # Only 1 game
            [(2024, 2, 55.0, 50.0, 50.0)],
            [(55.0,)],  # Can't compute std with n=1
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="CAR", season=2024, week=3)

        # Need at least 2 games for std → return default 0.50
        assert features["qbr_consistency"] == 0.50


# ============================================================
# Integration: full feature extraction
# ============================================================


class TestFullExtraction:
    """End-to-end feature extraction with realistic mock data."""

    def test_patrick_mahomes_example(self, mock_db):
        """Realistic example: Patrick Mahomes, KC, 2024 Week 10."""
        # Mock starting QB (Mahomes)
        mock_db.fetch_one.side_effect = [
            ("00-0033873", "Patrick Mahomes", 78.5, 10),
            # Season averages
            {"season_qbr_avg": 76.2, "season_pts_added_avg": 14.5},
            # Component averages
            {"pass_component_avg": 74.0, "run_component_avg": 62.0, "sack_component_avg": 48.0},
            # Qualified
            (True,),
            # ANY/A: 2500 yds, 20 TD, 8 INT, 100 sack yds, 320 att, 25 sacks
            (2500, 20, 8, 100, 320, 25),
        ]

        # Mock rolling features (4 weeks)
        mock_db.fetch_all.side_effect = [
            # Rolling QBR (Weeks 6-9)
            [(2024, 9, 80.1, 16.0, True), (2024, 8, 75.3, 12.5, True),
             (2024, 7, 78.0, 15.0, True), (2024, 6, 76.5, 14.0, True)],
            # Components
            [(2024, 9, 76.0, 64.0, 46.0), (2024, 8, 72.0, 60.0, 50.0),
             (2024, 7, 75.0, 62.0, 48.0), (2024, 6, 73.0, 62.0, 48.0)],
            # Consistency (QBR values)
            [(80.1,), (75.3,), (78.0,), (76.5,)],
        ]

        extractor = QBRFeatureExtractor(db=mock_db, lookback_window=4)
        features = extractor.extract(team="KC", season=2024, week=10)

        # Rolling QBR average: mean([80.1, 75.3, 78.0, 76.5]) = 77.475
        assert features["qbr_4wk_avg"] == pytest.approx(77.475, abs=0.1)

        # Rolling pts added: mean([16, 12.5, 15, 14]) = 14.375
        assert features["qbr_pts_added_4wk"] == pytest.approx(14.375, abs=0.1)

        # Season averages
        assert features["qbr_season_avg"] == pytest.approx(76.2, abs=0.1)
        assert features["qbr_season_pts_added"] == pytest.approx(14.5, abs=0.1)

        # Components
        assert features["qbr_pass_component_4wk"] == pytest.approx(74.0, abs=0.1)
        assert features["qbr_run_component_4wk"] == pytest.approx(62.0, abs=0.1)
        assert features["qbr_sack_component_4wk"] == pytest.approx(48.0, abs=0.1)

        # Consistency: 1 / (1 + std([80.1, 75.3, 78.0, 76.5]))
        import numpy as np
        qbr_vals = [80.1, 75.3, 78.0, 76.5]
        expected_consistency = 1.0 / (1.0 + np.std(qbr_vals))
        assert features["qbr_consistency"] == pytest.approx(expected_consistency, abs=0.01)

        # ANY/A: (2500 + 20*20 - 45*8 - 100) / (320 + 25)
        #      = (2500 + 400 - 360 - 100) / 345 = 2440 / 345 ≈ 7.072
        expected_any_a = (2500 + 20 * 20 - 45 * 8 - 100) / (320 + 25)
        assert features["qb_any_a_4wk"] == pytest.approx(expected_any_a, abs=0.01)

        # Qualified
        assert features["qb_qualified"] is True
