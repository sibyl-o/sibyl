"""NFL scores ingestion from ESPN public API.

Fetches game scores from ESPN's public scoreboard endpoint and updates
the games table with final results. No API key required.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"


class ScoresIngester:
    """Fetch NFL scores from ESPN and update the games table."""

    def __init__(self, db: Any = None, timeout: float = 30.0) -> None:
        self.db = db
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Return a shared async HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={"User-Agent": "Sibyl-NFL/1.0"},
                timeout=httpx.Timeout(self._timeout),
            )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def fetch_scores(self, season: int, week: int) -> list[dict[str, Any]]:
        """Fetch game scores from ESPN.

        Args:
            season: NFL season year.
            week: NFL week number (1-18 regular season, 19+ postseason).

        Returns:
            List of dicts with keys: game_id, home_team, away_team,
            home_score, away_score, status, kickoff.
        """
        client = await self._get_client()
        params: dict[str, str | int] = {
            "dates": str(season),
            "week": week,
            "seasontype": 2,  # Regular season
        }

        try:
            response = await client.get(ESPN_SCOREBOARD_URL, params=params)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "HTTP %d fetching scores: %s",
                exc.response.status_code,
                exc.response.text[:200],
            )
            return []
        except httpx.RequestError as exc:
            logger.warning("Request error fetching scores: %s", exc)
            return []

        return self._parse_scoreboard(data)

    def _parse_scoreboard(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Parse ESPN scoreboard JSON into a flat list of game records."""
        games: list[dict[str, Any]] = []
        events = data.get("events", [])

        for event in events:
            game_id = event.get("id", "")
            status_obj = event.get("status", {})
            status_type = status_obj.get("type", {})
            game_status = status_type.get("name", "")

            competitions = event.get("competitions", [])
            if not competitions:
                continue

            competition = competitions[0]
            competitors = competition.get("competitors", [])

            home_team = ""
            away_team = ""
            home_score: int | None = None
            away_score: int | None = None
            kickoff = competition.get("date", "")

            for comp in competitors:
                team_data = comp.get("team", {})
                abbreviation = team_data.get("abbreviation", "")
                score_str = comp.get("score", "")
                home_away = comp.get("homeAway", "")

                score_val: int | None = None
                if score_str:
                    try:
                        score_val = int(score_str)
                    except (ValueError, TypeError):
                        score_val = None

                if home_away == "home":
                    home_team = abbreviation
                    home_score = score_val
                else:
                    away_team = abbreviation
                    away_score = score_val

            games.append(
                {
                    "game_id": game_id,
                    "home_team": home_team,
                    "away_team": away_team,
                    "home_score": home_score,
                    "away_score": away_score,
                    "status": game_status,
                    "kickoff": kickoff,
                }
            )

        logger.info("Parsed %d games from ESPN scoreboard", len(games))
        return games

    async def ingest(self, season: int, week: int) -> int:
        """Fetch and update game scores. Returns count of records updated.

        Only updates games with status 'STATUS_FINAL' (completed games).

        Args:
            season: NFL season year.
            week: NFL week number.

        Returns:
            Count of game records updated.
        """
        games = await self.fetch_scores(season, week)
        if not games:
            logger.info("No scores found for season=%d week=%d", season, week)
            return 0

        updated = 0
        for game in games:
            if game["status"] != "STATUS_FINAL":
                continue

            if game["home_score"] is None or game["away_score"] is None:
                continue

            if self.db is not None:
                self._update_game_score(game)

            updated += 1

        logger.info(
            "Updated %d game scores for season=%d week=%d",
            updated,
            season,
            week,
        )
        return updated

    def _update_game_score(self, game: dict[str, Any]) -> None:
        """Update the games table with final scores."""
        if self.db is None:
            return

        query = """
            UPDATE games SET
                home_score = %(home_score)s,
                away_score = %(away_score)s,
                updated_at = NOW()
            WHERE season = (
                SELECT season FROM games
                WHERE home_team = %(home_team)s
                  AND away_team = %(away_team)s
                  AND kickoff >= %(kickoff)s::timestamptz - interval '7 days'
                ORDER BY kickoff DESC LIMIT 1
            )
            AND home_team = %(home_team)s
            AND away_team = %(away_team)s
            AND kickoff >= %(kickoff)s::timestamptz - interval '7 days'
        """
        try:
            self.db.execute(query, game)
        except Exception:
            logger.exception(
                "Error updating score for %s vs %s",
                game.get("home_team"),
                game.get("away_team"),
            )
