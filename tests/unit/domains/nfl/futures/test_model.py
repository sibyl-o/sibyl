"""Tests for NFL futures prediction model."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.futures.model import NFLFuturesModel
from sibyl.domains.nfl.futures.simulator import NFL_DIVISIONS


def _make_schedule_rows() -> list[tuple]:
    """Create DB-style rows for a minimal schedule."""
    rows = []
    week = 1
    for div_teams in NFL_DIVISIONS.values():
        for i, home in enumerate(div_teams):
            for away in div_teams[i + 1 :]:
                rows.append((home, away, week, "REG"))
                rows.append((away, home, week + 1, "REG"))
                week += 2
    return rows


def _make_game_rows(season: int) -> list[tuple]:
    """Create DB-style rows for completed games."""
    import random

    rng = random.Random(42)
    rows = []
    for div_teams in NFL_DIVISIONS.values():
        for i, home in enumerate(div_teams):
            for away in div_teams[i + 1 :]:
                hs = rng.randint(10, 35)
                as_ = rng.randint(10, 35)
                rows.append((home, away, hs, as_, "REG"))
    return rows


@pytest.fixture
def mock_db() -> MagicMock:
    db = MagicMock()

    def fetch_side_effect(query: str, params: tuple) -> list:
        if "home_score" in query:
            # Game results query
            return _make_game_rows(params[0])
        if "game_type" in query and "REG" in query:
            # Schedule query
            return _make_schedule_rows()
        if "coaching_staff" in query:
            return []
        return []

    db.fetch_all = MagicMock(side_effect=fetch_side_effect)
    return db


@pytest.fixture
def model(mock_db: MagicMock) -> NFLFuturesModel:
    return NFLFuturesModel(
        db=mock_db,
        n_sims=500,
        seed=42,
        elo_seasons=[2024, 2025],
    )


# ============================================================
# Loading
# ============================================================


class TestLoading:
    def test_load_builds_ratings(self, model: NFLFuturesModel):
        model.load()
        ratings = model.get_ratings_snapshot()
        assert len(ratings) > 0

    def test_auto_loads_on_predict(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-KC",
            extra={"team": "KC", "season": 2026},
        )
        prob = model.predict("KXSB-26-KC", meta)
        assert 0.0 < prob < 1.0

    def test_unload_clears_cache(self, model: NFLFuturesModel):
        model.load()
        assert model._loaded is True
        model.unload()
        assert model._loaded is False
        assert model._cache == {}


# ============================================================
# Predictions
# ============================================================


class TestPredictions:
    def test_super_bowl(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-KC",
            extra={"team": "KC", "season": 2026},
        )
        result = model.predict_full("KXSB-26-KC", meta)
        assert 0.01 <= result["probability"] <= 0.99
        assert result["model_type"] == "futures_elo_mc"
        assert result["n_sims"] == 500

    def test_afc_championship(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="afc_championship",
            raw_id="KXAFC-26-BUF",
            extra={
                "team": "BUF",
                "season": 2026,
                "conference": "AFC",
            },
        )
        result = model.predict_full("KXAFC-26-BUF", meta)
        assert 0.01 <= result["probability"] <= 0.99

    def test_division(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="division",
            raw_id="KXNFLDIV-26-AFCW-KC",
            extra={
                "team": "KC",
                "season": 2026,
                "division": "AFCW",
            },
        )
        result = model.predict_full("KXNFLDIV-26-AFCW-KC", meta)
        assert 0.01 <= result["probability"] <= 0.99

    def test_win_total_over(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="win_total",
            raw_id="KXNFL-26-WINTOTAL-KC-O3.5",
            extra={
                "team": "KC",
                "season": 2026,
                "direction": "over",
                "line": 3.5,
            },
        )
        result = model.predict_full("KXNFL-26-WINTOTAL-KC-O3.5", meta)
        assert 0.01 <= result["probability"] <= 0.99
        assert "expected_wins" in result
        assert "win_distribution" in result

    def test_win_total_under(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="win_total",
            raw_id="KXNFL-26-WINTOTAL-KC-U3.5",
            extra={
                "team": "KC",
                "season": 2026,
                "direction": "under",
                "line": 3.5,
            },
        )
        result = model.predict_full("KXNFL-26-WINTOTAL-KC-U3.5", meta)
        assert 0.01 <= result["probability"] <= 0.99

    def test_unsupported_type(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="mvp",
            raw_id="KXNFLMVP-26-mahomes",
            extra={"player_slug": "mahomes", "season": 2026},
        )
        result = model.predict_full("KXNFLMVP-26-mahomes", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0


# ============================================================
# Caching
# ============================================================


class TestCaching:
    def test_simulation_cached(self, model: NFLFuturesModel):
        meta = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-KC",
            extra={"team": "KC", "season": 2026},
        )
        p1 = model.predict("KXSB-26-KC", meta)
        p2 = model.predict("KXSB-26-KC", meta)
        # Same sim results → same probability
        assert p1 == p2

    def test_different_teams_same_sim(self, model: NFLFuturesModel):
        """Multiple teams in same season use same cached simulation."""
        meta_kc = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-KC",
            extra={"team": "KC", "season": 2026},
        )
        meta_buf = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-26-BUF",
            extra={"team": "BUF", "season": 2026},
        )
        model.predict("KXSB-26-KC", meta_kc)
        model.predict("KXSB-26-BUF", meta_buf)
        # Only one simulation should have been run
        assert len(model._cache) == 1


# ============================================================
# Coaching changes
# ============================================================


class TestCoachingChanges:
    def test_coaching_detection_graceful_on_missing_table(
        self,
        model: NFLFuturesModel,
    ):
        """If coaching_staff table doesn't exist, no crash."""
        model._db.fetch_all = MagicMock(side_effect=Exception("no table"))
        changes = model._detect_coaching_changes(2026)
        assert changes == {}
