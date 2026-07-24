"""MLB Stats API fetcher.

Wraps the public MLB Stats API (no auth required) to fetch game
schedules, standings, rosters, and per-player statistics.

API base: https://statsapi.mlb.com/api/v1

Usage:
    fetcher = MLBFetcher()
    games = fetcher.fetch_schedule(2025)
    standings = fetcher.fetch_standings(2025)
    roster = fetcher.fetch_roster(147, 2025)  # 147 = NYY
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MLB_API_BASE = "https://statsapi.mlb.com/api/v1"

# ---------------------------------------------------------------------------
# Team ID → abbreviation mapping for all 30 MLB franchises.
# IDs are the official MLB Stats API team IDs.
# ---------------------------------------------------------------------------
TEAM_MAP: dict[int, str] = {
    # American League East
    110: "BAL",  # Baltimore Orioles
    111: "BOS",  # Boston Red Sox
    147: "NYY",  # New York Yankees
    139: "TBR",  # Tampa Bay Rays
    141: "TOR",  # Toronto Blue Jays
    # American League Central
    145: "CWS",  # Chicago White Sox
    114: "CLE",  # Cleveland Guardians
    116: "DET",  # Detroit Tigers
    118: "KCR",  # Kansas City Royals
    142: "MIN",  # Minnesota Twins
    # American League West
    117: "HOU",  # Houston Astros
    108: "LAA",  # Los Angeles Angels
    133: "OAK",  # Oakland Athletics
    136: "SEA",  # Seattle Mariners
    140: "TEX",  # Texas Rangers
    # National League East
    144: "ATL",  # Atlanta Braves
    146: "MIA",  # Miami Marlins
    121: "NYM",  # New York Mets
    143: "PHI",  # Philadelphia Phillies
    120: "WSN",  # Washington Nationals
    # National League Central
    112: "CHC",  # Chicago Cubs
    113: "CIN",  # Cincinnati Reds
    158: "MIL",  # Milwaukee Brewers
    134: "PIT",  # Pittsburgh Pirates
    138: "STL",  # St. Louis Cardinals
    # National League West
    109: "ARI",  # Arizona Diamondbacks
    115: "COL",  # Colorado Rockies
    119: "LAD",  # Los Angeles Dodgers
    135: "SDP",  # San Diego Padres
    137: "SFG",  # San Francisco Giants
}

# Reverse mapping: abbreviation → team ID (useful for roster fetches).
_ABBR_TO_ID: dict[str, int] = {v: k for k, v in TEAM_MAP.items()}


class MLBFetcher:
    """Fetch data from the public MLB Stats API.

    Uses a synchronous httpx.Client internally. The API requires no
    authentication for schedule, standings, rosters, and player stats.

    Args:
        timeout: HTTP request timeout in seconds. Defaults to 30.
    """

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.Client(
            base_url=MLB_API_BASE,
            timeout=timeout,
            headers={"Accept": "application/json"},
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> MLBFetcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET an endpoint and return parsed JSON.

        Args:
            endpoint: Path relative to MLB_API_BASE (e.g. "/schedule").
            params: Optional query string parameters.

        Returns:
            Parsed JSON as a dict.

        Raises:
            httpx.HTTPStatusError: On non-2xx response.
        """
        resp = self._client.get(endpoint, params=params)
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()
        return result

    # ------------------------------------------------------------------
    # Schedule
    # ------------------------------------------------------------------

    def fetch_schedule(self, season: int) -> list[dict[str, Any]]:
        """Fetch the complete regular-season game schedule for a season.

        Calls ``/schedule`` with gameType=R (regular season) and
        sportId=1 (MLB). Returns parsed game rows ready for DB insert.

        Args:
            season: MLB season year (e.g. 2025).

        Returns:
            List of game dicts; each dict maps to a row in mlb_games.
        """
        raw = self._get(
            "/schedule",
            params={
                "sportId": 1,
                "season": season,
                "gameType": "R",
                "hydrate": "probablePitcher,venue,linescore",
            },
        )
        return self._parse_schedule(raw, season)

    def _parse_schedule(self, raw: dict[str, Any], season: int) -> list[dict[str, Any]]:
        """Parse a raw /schedule API response into flat game dicts.

        Args:
            raw: JSON response from the MLB /schedule endpoint.
            season: Season year used as a fallback if not in the response.

        Returns:
            List of dicts with keys matching mlb_games columns.
        """
        games: list[dict[str, Any]] = []
        for date_entry in raw.get("dates", []):
            for g in date_entry.get("games", []):
                game_id: int = int(g.get("gamePk", 0))
                if not game_id:
                    continue

                # Prefer statsapi's officialDate (the game's LOCAL calendar
                # date — what schedules, Kalshi tickers, and the MLB parser's
                # ET game_date all mean). The old fallback-only path took
                # .date() of the UTC gameDate, which rolls games starting
                # ≥20:00 ET onto the NEXT day: the (game_date, home, away)
                # join then misses, the evening slate serves starved stubs,
                # and re-fetches mint duplicate rows under both dates
                # (P0-3a, 2026-07-24). Fetcher fix ⇒ season re-ingest
                # (delete-season-then-insert; parquet/PG are the trainer SoT).
                official_date_str: str = g.get("officialDate", "")
                game_date_str: str = g.get("gameDate", "")
                try:
                    if official_date_str:
                        game_date: date = date.fromisoformat(official_date_str)
                    else:
                        game_date = datetime.fromisoformat(
                            game_date_str.replace("Z", "+00:00")
                        ).date()
                except (ValueError, AttributeError):
                    game_date = date(season, 1, 1)

                teams_node = g.get("teams", {})
                home_node = teams_node.get("home", {})
                away_node = teams_node.get("away", {})

                home_id: int = int(home_node.get("team", {}).get("id", 0))
                away_id: int = int(away_node.get("team", {}).get("id", 0))
                home_team: str = TEAM_MAP.get(home_id, "UNK")
                away_team: str = TEAM_MAP.get(away_id, "UNK")

                # Scores are only present for completed games.
                home_score_raw = home_node.get("score")
                away_score_raw = away_node.get("score")
                home_score: int | None = int(home_score_raw) if home_score_raw is not None else None
                away_score: int | None = int(away_score_raw) if away_score_raw is not None else None

                # Probable pitchers (may be absent for future games).
                home_starter_id: int | None = None
                away_starter_id: int | None = None
                hp = home_node.get("probablePitcher")
                ap = away_node.get("probablePitcher")
                if hp:
                    home_starter_id = int(hp.get("id", 0)) or None
                if ap:
                    away_starter_id = int(ap.get("id", 0)) or None

                venue_node = g.get("venue", {})
                venue: str | None = venue_node.get("name")

                status_node = g.get("status", {})
                status: str = status_node.get("detailedState", "Final")

                day_night_raw: str = g.get("dayNight", "")
                day_night: str | None = day_night_raw[0].upper() if day_night_raw else None

                doubleheader: str = g.get("doubleHeader", "N")
                game_number: int = int(g.get("gameNumber", 1))
                series_game_number_raw = g.get("seriesGameNumber")
                series_length_raw = g.get("gamesInSeries")
                series_game_number: int | None = (
                    int(series_game_number_raw) if series_game_number_raw is not None else None
                )
                series_length: int | None = (
                    int(series_length_raw) if series_length_raw is not None else None
                )

                games.append(
                    {
                        "game_id": game_id,
                        "season": season,
                        "game_date": game_date,
                        "home_team": home_team,
                        "away_team": away_team,
                        "home_score": home_score,
                        "away_score": away_score,
                        "venue": venue,
                        "day_night": day_night,
                        "home_starter_id": home_starter_id,
                        "away_starter_id": away_starter_id,
                        "doubleheader": doubleheader,
                        "game_number": game_number,
                        "status": status,
                        "series_game_number": series_game_number,
                        "series_length": series_length,
                    }
                )
        return games

    # ------------------------------------------------------------------
    # Standings
    # ------------------------------------------------------------------

    def fetch_standings(
        self,
        season: int,
        as_of: date | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch division standings for a season.

        Calls ``/standings`` for all six divisions (leagueId 103=AL,
        104=NL). If as_of is supplied it is passed as the ``date``
        parameter so you can retrieve historical snapshots.

        Args:
            season: MLB season year.
            as_of: Optional date for point-in-time standings.

        Returns:
            List of standing dicts; each dict maps to a row in mlb_standings.
        """
        params: dict[str, Any] = {
            "leagueId": "103,104",
            "season": season,
            "standingsTypes": "regularSeason",
        }
        if as_of is not None:
            params["date"] = as_of.strftime("%m/%d/%Y")

        raw = self._get("/standings", params=params)
        return self._parse_standings(raw, season, as_of or date.today())

    def _parse_standings(
        self,
        raw: dict[str, Any],
        season: int,
        as_of: date,
    ) -> list[dict[str, Any]]:
        """Parse a raw /standings response into flat standing dicts.

        Args:
            raw: JSON response from the MLB /standings endpoint.
            season: Season year for the standing rows.
            as_of: Snapshot date stored in each row.

        Returns:
            List of dicts with keys matching mlb_standings columns.
        """
        rows: list[dict[str, Any]] = []
        for record in raw.get("records", []):
            division_node = record.get("division", {})
            division_name: str = division_node.get("nameShort", "")
            # nameShort is e.g. "AL East", "NL West" — abbreviate to 4 chars.
            division: str = division_name.replace(" ", "")[:4].upper() if division_name else "UNK"
            league: str = division[:2]  # "AL" or "NL"

            for team_rec in record.get("teamRecords", []):
                team_id = int(team_rec.get("team", {}).get("id", 0))
                team: str = TEAM_MAP.get(team_id, "UNK")

                wins: int = int(team_rec.get("wins", 0))
                losses: int = int(team_rec.get("losses", 0))

                run_diff_raw = team_rec.get("runDifferential", 0)
                run_diff: int = int(run_diff_raw) if run_diff_raw is not None else 0

                gb_raw: str = str(team_rec.get("gamesBack", "0"))
                if gb_raw in ("-", "—", ""):
                    games_back: float = 0.0
                else:
                    try:
                        games_back = float(gb_raw)
                    except ValueError:
                        games_back = 0.0

                rows.append(
                    {
                        "season": season,
                        "team": team,
                        "as_of_date": as_of,
                        "wins": wins,
                        "losses": losses,
                        "run_diff": run_diff,
                        "division": division,
                        "league": league,
                        "games_back": games_back,
                    }
                )
        return rows

    # ------------------------------------------------------------------
    # Player stats
    # ------------------------------------------------------------------

    def fetch_player_stats(
        self,
        player_id: int,
        season: int,
        group: str = "hitting",
    ) -> dict[str, Any]:
        """Fetch season stats for a single player.

        Args:
            player_id: MLB Stats API player ID.
            season: Season year.
            group: Stat group — "hitting", "pitching", or "fielding".

        Returns:
            Raw stats dict from the API (first split entry), or empty dict
            if no stats are available for this player/season/group.
        """
        raw = self._get(
            f"/people/{player_id}/stats",
            params={
                "stats": "season",
                "season": season,
                "group": group,
            },
        )
        stats_list = raw.get("stats", [])
        if not stats_list:
            return {}
        splits = stats_list[0].get("splits", [])
        if not splits:
            return {}
        stat_block: dict[str, Any] = splits[0].get("stat", {})
        return stat_block

    # ------------------------------------------------------------------
    # Rosters
    # ------------------------------------------------------------------

    def fetch_roster(
        self,
        team_id: int,
        season: int,
    ) -> list[dict[str, Any]]:
        """Fetch the 40-man roster for a team.

        Args:
            team_id: MLB Stats API team ID (see TEAM_MAP for all IDs).
            season: Season year.

        Returns:
            List of player dicts with keys matching mlb_rosters columns.
        """
        raw = self._get(
            f"/teams/{team_id}/roster",
            params={
                "rosterType": "40Man",
                "season": season,
                "hydrate": (
                    "person(fullName,currentAge,birthCity,batSide,pitchHand,primaryPosition)"
                ),
            },
        )
        team_abbr: str = TEAM_MAP.get(team_id, "UNK")
        players: list[dict[str, Any]] = []
        for entry in raw.get("roster", []):
            person = entry.get("person", {})
            player_id: int = int(person.get("id", 0))
            if not player_id:
                continue
            full_name: str = person.get("fullName", "")
            position_node = entry.get("position", {})
            position: str | None = position_node.get("abbreviation")
            bat_side_node = person.get("batSide", {})
            bats: str | None = bat_side_node.get("code")
            throw_side_node = person.get("pitchHand", {})
            throws: str | None = throw_side_node.get("code")
            status_node = entry.get("status", {})
            status: str | None = status_node.get("description")
            players.append(
                {
                    "season": season,
                    "team": team_abbr,
                    "player_id": player_id,
                    "full_name": full_name,
                    "position": position,
                    "bats": bats,
                    "throws": throws,
                    "status": status,
                }
            )
        return players
