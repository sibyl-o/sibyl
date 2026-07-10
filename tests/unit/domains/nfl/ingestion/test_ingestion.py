"""Tests for NFL ingestion modules (odds, scores, QBR).

All external HTTP calls are mocked via httpx.AsyncClient.
DB interactions use unittest.mock.AsyncMock / MagicMock.
"""

from __future__ import annotations

from datetime import UTC
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.nfl.ingestion.odds_ingest import (
    DEFAULT_BOOKMAKERS,
    DEFAULT_MARKETS,
    ODDS_API_BASE,
    OddsConfig,
    OddsIngester,
)
from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester
from sibyl.domains.nfl.ingestion.scores_ingest import ScoresIngester
from sibyl.monitoring.opportunities.odds_budget import OddsBudget

# ============================================================================
# Fixtures
# ============================================================================


SAMPLE_EVENTS_RESPONSE = [
    {
        "id": "event_001",
        "sport_key": "americanfootball_nfl",
        "commence_time": "2026-09-10T00:20:00Z",
        "home_team": "Kansas City Chiefs",
        "away_team": "Baltimore Ravens",
    },
    {
        "id": "event_002",
        "sport_key": "americanfootball_nfl",
        "commence_time": "2026-09-10T17:00:00Z",
        "home_team": "Detroit Lions",
        "away_team": "Los Angeles Rams",
    },
]


SAMPLE_ODDS_RESPONSE = {
    "id": "event_001",
    "sport_key": "americanfootball_nfl",
    "home_team": "Kansas City Chiefs",
    "away_team": "Baltimore Ravens",
    "bookmakers": [
        {
            "key": "draftkings",
            "title": "DraftKings",
            "last_update": "2026-09-09T18:00:00Z",
            "markets": [
                {
                    "key": "spreads",
                    "outcomes": [
                        {
                            "name": "Kansas City Chiefs",
                            "price": -110,
                            "point": -3.5,
                        },
                        {
                            "name": "Baltimore Ravens",
                            "price": -110,
                            "point": 3.5,
                        },
                    ],
                },
                {
                    "key": "totals",
                    "outcomes": [
                        {"name": "Over", "price": -110, "point": 47.5},
                        {"name": "Under", "price": -110, "point": 47.5},
                    ],
                },
                {
                    "key": "h2h",
                    "outcomes": [
                        {"name": "Kansas City Chiefs", "price": -175},
                        {"name": "Baltimore Ravens", "price": +150},
                    ],
                },
            ],
        },
    ],
}


SAMPLE_ESPN_SCOREBOARD = {
    "events": [
        {
            "id": "401547417",
            "status": {
                "type": {"name": "STATUS_FINAL"},
            },
            "competitions": [
                {
                    "date": "2026-09-10T00:20:00Z",
                    "competitors": [
                        {
                            "homeAway": "home",
                            "score": "27",
                            "team": {"abbreviation": "KC"},
                        },
                        {
                            "homeAway": "away",
                            "score": "20",
                            "team": {"abbreviation": "BAL"},
                        },
                    ],
                }
            ],
        },
        {
            "id": "401547418",
            "status": {
                "type": {"name": "STATUS_IN_PROGRESS"},
            },
            "competitions": [
                {
                    "date": "2026-09-10T17:00:00Z",
                    "competitors": [
                        {
                            "homeAway": "home",
                            "score": "14",
                            "team": {"abbreviation": "DET"},
                        },
                        {
                            "homeAway": "away",
                            "score": "10",
                            "team": {"abbreviation": "LAR"},
                        },
                    ],
                }
            ],
        },
    ]
}


SAMPLE_ESPN_QBR = {
    "athletes": [
        {
            "athlete": {
                "id": "3139477",
                "displayName": "Patrick Mahomes",
            },
            "team": {"abbreviation": "KC"},
            "qualified": True,
            "categories": [
                {"name": "qbr", "totals": [78.5]},
                {"name": "ptsAdded", "totals": [6.2]},
                {"name": "plays", "totals": [42]},
                {"name": "pass", "totals": [4.8]},
                {"name": "run", "totals": [1.1]},
                {"name": "sack", "totals": [-0.3]},
                {"name": "penalty", "totals": [0.1]},
            ],
        },
        {
            "athlete": {
                "id": "3916387",
                "displayName": "Lamar Jackson",
            },
            "team": {"abbreviation": "BAL"},
            "qualified": True,
            "categories": [
                {"name": "qbr", "totals": [72.3]},
                {"name": "ptsAdded", "totals": [4.8]},
                {"name": "plays", "totals": [38]},
                {"name": "pass", "totals": [3.2]},
                {"name": "run", "totals": [2.5]},
                {"name": "sack", "totals": [-0.2]},
            ],
        },
    ]
}


def _mock_response(
    data: dict | list,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Build a mock httpx.Response from JSON-serializable data."""
    default_headers = {
        "x-requests-remaining": "450",
        "x-requests-used": "50",
    }
    if headers:
        default_headers.update(headers)
    return httpx.Response(
        status_code=status_code,
        json=data,
        headers=default_headers,
        request=httpx.Request("GET", "https://example.com"),
    )


# ============================================================================
# OddsConfig Tests
# ============================================================================


class TestOddsConfig:
    def test_defaults(self):
        config = OddsConfig()
        assert config.api_key == ""
        assert config.base_url == ODDS_API_BASE
        assert config.sport == "americanfootball_nfl"
        assert config.bookmakers == list(DEFAULT_BOOKMAKERS)
        assert config.markets == list(DEFAULT_MARKETS)
        # Budget pin (2026-07-10): h2h must stay OUT of the default markets —
        # it bills a third of every odds call (historical: 10 credits/market)
        # and feeds no consumer (moneylines come free via nflverse in games).
        assert "h2h" not in DEFAULT_MARKETS
        assert config.timeout == 30.0

    def test_from_env_reads_key(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ODDS_API_KEY", "test-key-123")
        config = OddsConfig.from_env()
        assert config.api_key == "test-key-123"

    def test_from_env_empty_key(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("ODDS_API_KEY", raising=False)
        config = OddsConfig.from_env()
        assert config.api_key == ""

    def test_custom_bookmakers(self):
        config = OddsConfig(bookmakers=["pinnacle"])
        assert config.bookmakers == ["pinnacle"]

    def test_bookmakers_default_not_shared(self):
        """Verify default_factory creates independent list instances."""
        c1 = OddsConfig()
        c2 = OddsConfig()
        c1.bookmakers.append("betrivers")
        assert "betrivers" not in c2.bookmakers


# ============================================================================
# OddsIngester Tests
# ============================================================================


class TestOddsIngester:
    def test_missing_api_key_raises(self):
        ingester = OddsIngester(config=OddsConfig(api_key=""))
        with pytest.raises(ValueError, match="ODDS_API_KEY is required"):
            ingester._validate_api_key()

    def test_valid_api_key_passes(self):
        ingester = OddsIngester(config=OddsConfig(api_key="abc123"))
        ingester._validate_api_key()  # Should not raise

    @pytest.mark.asyncio
    async def test_fetch_events_success(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_EVENTS_RESPONSE))
        ingester._client = mock_client

        events = await ingester.fetch_events()

        assert len(events) == 2
        assert events[0]["id"] == "event_001"
        assert events[1]["home_team"] == "Detroit Lions"
        mock_client.get.assert_called_once()

    @pytest.mark.asyncio
    async def test_fetch_events_http_error(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(
            return_value=_mock_response({"message": "unauthorized"}, status_code=401)
        )
        ingester._client = mock_client

        events = await ingester.fetch_events()
        assert events == []

    @pytest.mark.asyncio
    async def test_fetch_events_no_api_key_raises(self):
        ingester = OddsIngester(config=OddsConfig(api_key=""))
        with pytest.raises(ValueError, match="ODDS_API_KEY"):
            await ingester.fetch_events()

    @pytest.mark.asyncio
    async def test_fetch_odds_success(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ODDS_RESPONSE))
        ingester._client = mock_client

        odds = await ingester.fetch_odds("event_001")

        assert odds["id"] == "event_001"
        assert len(odds["bookmakers"]) == 1
        assert odds["bookmakers"][0]["key"] == "draftkings"
        assert len(odds["bookmakers"][0]["markets"]) == 3

    @pytest.mark.asyncio
    async def test_fetch_odds_http_error(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(
            return_value=_mock_response({"error": "not found"}, status_code=404)
        )
        ingester._client = mock_client

        odds = await ingester.fetch_odds("bad_event")
        assert odds == {}

    def test_parse_odds_rows_spreads(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        from datetime import datetime

        captured = datetime(2026, 9, 9, 18, 0, 0, tzinfo=UTC)
        event = SAMPLE_EVENTS_RESPONSE[0]

        rows = ingester._parse_odds_rows(event, SAMPLE_ODDS_RESPONSE, captured)

        # 1 bookmaker x 3 markets = 3 rows
        assert len(rows) == 3

        spread_row = [r for r in rows if r["market_type"] == "spreads"][0]
        assert spread_row["game_id"] == "event_001"
        assert spread_row["bookmaker"] == "draftkings"
        assert spread_row["home_spread"] == -3.5
        assert spread_row["away_spread"] == 3.5
        assert spread_row["home_spread_price"] == -110
        assert spread_row["away_spread_price"] == -110

    def test_parse_odds_rows_totals(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        from datetime import datetime

        captured = datetime(2026, 9, 9, 18, 0, 0, tzinfo=UTC)
        event = SAMPLE_EVENTS_RESPONSE[0]

        rows = ingester._parse_odds_rows(event, SAMPLE_ODDS_RESPONSE, captured)

        totals_row = [r for r in rows if r["market_type"] == "totals"][0]
        assert totals_row["over_under"] == 47.5
        assert totals_row["over_price"] == -110
        assert totals_row["under_price"] == -110

    def test_parse_odds_rows_moneyline(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        from datetime import datetime

        captured = datetime(2026, 9, 9, 18, 0, 0, tzinfo=UTC)
        event = SAMPLE_EVENTS_RESPONSE[0]

        rows = ingester._parse_odds_rows(event, SAMPLE_ODDS_RESPONSE, captured)

        h2h_row = [r for r in rows if r["market_type"] == "h2h"][0]
        assert h2h_row["home_moneyline"] == -175
        assert h2h_row["away_moneyline"] == 150

    def test_parse_odds_rows_empty_bookmakers(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        from datetime import datetime

        captured = datetime(2026, 9, 9, 18, 0, 0, tzinfo=UTC)
        event = SAMPLE_EVENTS_RESPONSE[0]
        empty_odds: dict = {"bookmakers": []}

        rows = ingester._parse_odds_rows(event, empty_odds, captured)
        assert rows == []

    @pytest.mark.asyncio
    async def test_ingest_returns_count(self):
        config = OddsConfig(api_key="test-key")
        mock_db = MagicMock()
        ingester = OddsIngester(config=config, db=mock_db, budget=OddsBudget(persist_path=None))

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False

        # ONE bulk call returns every game with nested odds (2 events here).
        mock_client.get = AsyncMock(
            return_value=_mock_response([SAMPLE_ODDS_RESPONSE, SAMPLE_ODDS_RESPONSE])
        )
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        # 2 events x 3 markets each = 6 rows
        assert count == 6
        assert mock_db.execute.called
        # Bulk path = a single HTTP request, not events + per-event loop.
        assert mock_client.get.await_count == 1

    @pytest.mark.asyncio
    async def test_ingest_no_events(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config, budget=OddsBudget(persist_path=None))

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response([]))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 0

    @pytest.mark.asyncio
    async def test_ingest_no_db(self):
        """Ingest without a DB handle should still count rows."""
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config, db=None, budget=OddsBudget(persist_path=None))

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(
            return_value=_mock_response([SAMPLE_ODDS_RESPONSE, SAMPLE_ODDS_RESPONSE])
        )
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 6

    @pytest.mark.asyncio
    async def test_fetch_bulk_odds_records_quota(self, tmp_path):
        """Bulk fetch returns the event list and syncs the budget from headers."""
        budget = OddsBudget(persist_path=tmp_path / "b.json")
        ingester = OddsIngester(config=OddsConfig(api_key="test-key"), budget=budget)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(
            return_value=_mock_response(
                [SAMPLE_ODDS_RESPONSE],
                headers={"x-requests-remaining": "123", "x-requests-used": "377"},
            )
        )
        ingester._client = mock_client

        events = await ingester.fetch_bulk_odds()
        assert len(events) == 1
        assert budget.remaining() == 123

    @pytest.mark.asyncio
    async def test_bulk_odds_budget_gate_skips_call(self, tmp_path):
        """An exhausted budget short-circuits before any HTTP request."""
        budget = OddsBudget(persist_path=tmp_path / "b.json")
        budget.mark_exhausted()
        ingester = OddsIngester(config=OddsConfig(api_key="test-key"), budget=budget)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock()
        ingester._client = mock_client

        events = await ingester.fetch_bulk_odds()
        assert events == []
        mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_client(self):
        config = OddsConfig(api_key="test-key")
        ingester = OddsIngester(config=config)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        ingester._client = mock_client

        await ingester.close()
        mock_client.aclose.assert_called_once()


# ============================================================================
# ScoresIngester Tests
# ============================================================================


class TestScoresIngester:
    @pytest.mark.asyncio
    async def test_fetch_scores_success(self):
        ingester = ScoresIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_SCOREBOARD))
        ingester._client = mock_client

        scores = await ingester.fetch_scores(season=2026, week=1)

        assert len(scores) == 2

        final_game = scores[0]
        assert final_game["game_id"] == "401547417"
        assert final_game["home_team"] == "KC"
        assert final_game["away_team"] == "BAL"
        assert final_game["home_score"] == 27
        assert final_game["away_score"] == 20
        assert final_game["status"] == "STATUS_FINAL"

        in_progress = scores[1]
        assert in_progress["status"] == "STATUS_IN_PROGRESS"

    @pytest.mark.asyncio
    async def test_fetch_scores_http_error(self):
        ingester = ScoresIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"error": "bad"}, status_code=500))
        ingester._client = mock_client

        scores = await ingester.fetch_scores(season=2026, week=1)
        assert scores == []

    @pytest.mark.asyncio
    async def test_fetch_scores_empty_events(self):
        ingester = ScoresIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"events": []}))
        ingester._client = mock_client

        scores = await ingester.fetch_scores(season=2026, week=1)
        assert scores == []

    def test_parse_scoreboard_final_game(self):
        ingester = ScoresIngester()
        games = ingester._parse_scoreboard(SAMPLE_ESPN_SCOREBOARD)

        assert len(games) == 2
        assert games[0]["home_score"] == 27
        assert games[0]["away_score"] == 20

    def test_parse_scoreboard_no_competitions(self):
        ingester = ScoresIngester()
        data: dict = {
            "events": [
                {
                    "id": "123",
                    "status": {"type": {"name": "STATUS_FINAL"}},
                    "competitions": [],
                }
            ]
        }
        games = ingester._parse_scoreboard(data)
        assert len(games) == 0

    def test_parse_scoreboard_missing_score(self):
        ingester = ScoresIngester()
        data: dict = {
            "events": [
                {
                    "id": "123",
                    "status": {"type": {"name": "STATUS_SCHEDULED"}},
                    "competitions": [
                        {
                            "date": "2026-09-10T17:00:00Z",
                            "competitors": [
                                {
                                    "homeAway": "home",
                                    "score": "",
                                    "team": {"abbreviation": "KC"},
                                },
                                {
                                    "homeAway": "away",
                                    "score": "",
                                    "team": {"abbreviation": "BAL"},
                                },
                            ],
                        }
                    ],
                }
            ]
        }
        games = ingester._parse_scoreboard(data)
        assert len(games) == 1
        assert games[0]["home_score"] is None
        assert games[0]["away_score"] is None

    @pytest.mark.asyncio
    async def test_ingest_only_final_games(self):
        mock_db = MagicMock()
        ingester = ScoresIngester(db=mock_db)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_SCOREBOARD))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)

        # Only 1 of the 2 games has STATUS_FINAL
        assert count == 1
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_ingest_no_scores(self):
        ingester = ScoresIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"events": []}))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 0

    @pytest.mark.asyncio
    async def test_ingest_no_db(self):
        """Ingest without DB still counts final games."""
        ingester = ScoresIngester(db=None)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_SCOREBOARD))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 1


# ============================================================================
# QBRIngester Tests
# ============================================================================


class TestQBRIngester:
    @pytest.mark.asyncio
    async def test_fetch_qbr_success(self):
        ingester = QBRIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_QBR))
        ingester._client = mock_client

        rows = await ingester.fetch_qbr(season=2026, week=1)

        assert len(rows) == 2

        mahomes = rows[0]
        assert mahomes["player_id"] == "3139477"
        assert mahomes["name_display"] == "Patrick Mahomes"
        assert mahomes["team_abb"] == "KC"
        assert mahomes["qbr_total"] == 78.5
        assert mahomes["pts_added"] == 6.2
        assert mahomes["qb_plays"] == 42
        assert mahomes["pass"] == 4.8
        assert mahomes["run"] == 1.1
        assert mahomes["sack"] == -0.3
        assert mahomes["qualified"] is True
        assert mahomes["season"] == 2026
        assert mahomes["game_week"] == 1
        assert mahomes["season_type"] == "Regular"

        jackson = rows[1]
        assert jackson["player_id"] == "3916387"
        assert jackson["qbr_total"] == 72.3

    @pytest.mark.asyncio
    async def test_fetch_qbr_http_error(self):
        ingester = QBRIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"error": "bad"}, status_code=500))
        ingester._client = mock_client

        rows = await ingester.fetch_qbr(season=2026, week=1)
        assert rows == []

    @pytest.mark.asyncio
    async def test_fetch_qbr_empty_athletes(self):
        ingester = QBRIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"athletes": []}))
        ingester._client = mock_client

        rows = await ingester.fetch_qbr(season=2026, week=1)
        assert rows == []

    def test_parse_qbr_response_categories(self):
        ingester = QBRIngester()
        rows = ingester._parse_qbr_response(SAMPLE_ESPN_QBR, season=2025, week=10)

        assert len(rows) == 2
        assert rows[0]["season"] == 2025
        assert rows[0]["game_week"] == 10

    def test_parse_qbr_response_no_player_id(self):
        """Athletes without an ID are skipped."""
        ingester = QBRIngester()
        data: dict = {
            "athletes": [
                {
                    "athlete": {"id": "", "displayName": "Unknown QB"},
                    "team": {"abbreviation": "UNK"},
                    "qualified": False,
                    "categories": [
                        {"name": "qbr", "totals": [50.0]},
                    ],
                }
            ]
        }
        rows = ingester._parse_qbr_response(data, season=2026, week=1)
        assert rows == []

    def test_parse_qbr_response_alternate_shape(self):
        """Test fallback to categories.athletes nesting."""
        ingester = QBRIngester()
        data: dict = {
            "categories": [
                {
                    "athletes": [
                        {
                            "athlete": {
                                "id": "12345",
                                "displayName": "Test QB",
                            },
                            "team": {"abbreviation": "TST"},
                            "qualified": False,
                            "categories": [
                                {"name": "qbr", "totals": [55.0]},
                            ],
                        }
                    ]
                }
            ]
        }
        rows = ingester._parse_qbr_response(data, season=2026, week=1)
        assert len(rows) == 1
        assert rows[0]["player_id"] == "12345"
        assert rows[0]["qbr_total"] == 55.0

    @pytest.mark.asyncio
    async def test_ingest_returns_count(self):
        mock_db = MagicMock()
        ingester = QBRIngester(db=mock_db)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_QBR))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)

        assert count == 2
        assert mock_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_ingest_no_data(self):
        ingester = QBRIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response({"athletes": []}))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 0

    @pytest.mark.asyncio
    async def test_ingest_no_db(self):
        """Ingest without DB still returns count."""
        ingester = QBRIngester(db=None)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_QBR))
        ingester._client = mock_client

        count = await ingester.ingest(season=2026, week=1)
        assert count == 2

    @pytest.mark.asyncio
    async def test_close_client(self):
        ingester = QBRIngester()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        ingester._client = mock_client

        await ingester.close()
        mock_client.aclose.assert_called_once()

    @pytest.mark.asyncio
    async def test_db_error_does_not_crash(self):
        """DB errors should be logged, not propagated."""
        mock_db = MagicMock()
        mock_db.execute.side_effect = Exception("DB connection lost")
        ingester = QBRIngester(db=mock_db)

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.is_closed = False
        mock_client.get = AsyncMock(return_value=_mock_response(SAMPLE_ESPN_QBR))
        ingester._client = mock_client

        # Should not raise despite DB errors
        count = await ingester.ingest(season=2026, week=1)
        assert count == 2
