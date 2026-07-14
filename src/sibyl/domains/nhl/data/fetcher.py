"""NHL Stats API fetcher.

Wraps the public NHL Stats API (no auth required) to fetch game
schedules, standings, rosters, and per-player statistics.

API base: https://api-web.nhle.com

Usage:
    fetcher = NHLFetcher()
    games = fetcher.fetch_schedule_by_date("2026-01-15")
    standings = fetcher.fetch_standings(2026)
    roster = fetcher.fetch_roster("TOR", 2026)
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NHL_API_BASE = "https://api-web.nhle.com"

# ---------------------------------------------------------------------------
# All 32 NHL franchises: abbreviation -> team name.
# Abbreviations match the NHL API's ``teamAbbrev`` field.
# ---------------------------------------------------------------------------
TEAM_MAP: dict[str, str] = {
    # Atlantic Division (Eastern Conference)
    "BOS": "Boston Bruins",
    "BUF": "Buffalo Sabres",
    "DET": "Detroit Red Wings",
    "FLA": "Florida Panthers",
    "MTL": "Montreal Canadiens",
    "OTT": "Ottawa Senators",
    "TBL": "Tampa Bay Lightning",
    "TOR": "Toronto Maple Leafs",
    # Metropolitan Division (Eastern Conference)
    "CAR": "Carolina Hurricanes",
    "CBJ": "Columbus Blue Jackets",
    "NJD": "New Jersey Devils",
    "NYI": "New York Islanders",
    "NYR": "New York Rangers",
    "PHI": "Philadelphia Flyers",
    "PIT": "Pittsburgh Penguins",
    "WSH": "Washington Capitals",
    # Central Division (Western Conference)
    "UTA": "Utah Hockey Club",
    "CHI": "Chicago Blackhawks",
    "COL": "Colorado Avalanche",
    "DAL": "Dallas Stars",
    "MIN": "Minnesota Wild",
    "NSH": "Nashville Predators",
    "STL": "St. Louis Blues",
    "WPG": "Winnipeg Jets",
    # Pacific Division (Western Conference)
    "ANA": "Anaheim Ducks",
    "CGY": "Calgary Flames",
    "EDM": "Edmonton Oilers",
    "LAK": "Los Angeles Kings",
    "SJS": "San Jose Sharks",
    "SEA": "Seattle Kraken",
    "VAN": "Vancouver Canucks",
    "VGK": "Vegas Golden Knights",
}

# Division membership for each team.
TEAM_DIVISION: dict[str, str] = {}
for _t in ("BOS", "BUF", "DET", "FLA", "MTL", "OTT", "TBL", "TOR"):
    TEAM_DIVISION[_t] = "ATL"
for _t in ("CAR", "CBJ", "NJD", "NYI", "NYR", "PHI", "PIT", "WSH"):
    TEAM_DIVISION[_t] = "MET"
for _t in ("UTA", "CHI", "COL", "DAL", "MIN", "NSH", "STL", "WPG"):
    TEAM_DIVISION[_t] = "CEN"
for _t in ("ANA", "CGY", "EDM", "LAK", "SJS", "SEA", "VAN", "VGK"):
    TEAM_DIVISION[_t] = "PAC"

# Conference membership for each team.
TEAM_CONFERENCE: dict[str, str] = {}
for _t in (
    "BOS",
    "BUF",
    "DET",
    "FLA",
    "MTL",
    "OTT",
    "TBL",
    "TOR",
    "CAR",
    "CBJ",
    "NJD",
    "NYI",
    "NYR",
    "PHI",
    "PIT",
    "WSH",
):
    TEAM_CONFERENCE[_t] = "E"
for _t in (
    "UTA",
    "CHI",
    "COL",
    "DAL",
    "MIN",
    "NSH",
    "STL",
    "WPG",
    "ANA",
    "CGY",
    "EDM",
    "LAK",
    "SJS",
    "SEA",
    "VAN",
    "VGK",
):
    TEAM_CONFERENCE[_t] = "W"


class NHLFetcher:
    """Fetch data from the public NHL Stats API.

    Uses a synchronous httpx.Client internally. The API requires no
    authentication for schedule, standings, rosters, and player stats.

    Args:
        timeout: HTTP request timeout in seconds. Defaults to 30.
    """

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.Client(
            base_url=NHL_API_BASE,
            timeout=timeout,
            headers={"Accept": "application/json"},
            follow_redirects=True,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> NHLFetcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        """GET an endpoint and return parsed JSON.

        Raises:
            httpx.HTTPStatusError: On non-2xx response.
        """
        resp = self._client.get(endpoint, params=params)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _season_str(end_year: int) -> str:
        """Convert end-year integer to NHL API season string.

        Args:
            end_year: Season end year (e.g. 2026).

        Returns:
            ``'20252026'`` for ``end_year=2026``.
        """
        return f"{end_year - 1}{end_year}"

    # ------------------------------------------------------------------
    # Schedule / Scores
    # ------------------------------------------------------------------

    def fetch_schedule_by_date(self, date_str: str) -> list[dict[str, Any]]:
        """Fetch games for a single date.

        Args:
            date_str: Date in ``YYYY-MM-DD`` format.

        Returns:
            List of game dicts matching ``nhl_games`` columns.
        """
        raw = self._get(f"/v1/score/{date_str}")
        return self._parse_score_response(raw, date_str)

    def _parse_score_response(self, raw: dict[str, Any], date_str: str) -> list[dict[str, Any]]:
        """Parse ``/v1/score/{date}`` response into flat game dicts."""
        games: list[dict[str, Any]] = []
        try:
            game_date = date.fromisoformat(date_str)
        except (ValueError, TypeError):
            game_date = date.today()

        for g in raw.get("games", []):
            game_id = int(g.get("id", 0))
            if not game_id:
                continue

            home_node = g.get("homeTeam", {})
            away_node = g.get("awayTeam", {})
            home_abbr: str = home_node.get("abbrev", "UNK")
            away_abbr: str = away_node.get("abbrev", "UNK")

            api_season = g.get("season")
            if api_season:
                end_year = int(str(api_season)[4:])
            else:
                # Season END year (keep in sync with parser._parse_game_date):
                # Sep-Dec games belong to season year+1
                # (was a no-op ternary — both branches returned .year,
                # mislabeling every Oct-Dec game this fallback ever touched).
                end_year = game_date.year + 1 if game_date.month >= 9 else game_date.year

            game_type_raw = g.get("gameType", 2)
            game_type = {2: "R", 3: "P", 1: "PR"}.get(int(game_type_raw), "R")

            home_score_raw = home_node.get("score")
            away_score_raw = away_node.get("score")
            home_score = int(home_score_raw) if home_score_raw is not None else None
            away_score = int(away_score_raw) if away_score_raw is not None else None

            game_state = g.get("gameState", "FUT")
            period_raw = g.get("period")
            home_sog = home_node.get("sog")
            away_sog = away_node.get("sog")

            # Scheduled puck drop: the API's startTimeUTC is a full UTC instant (e.g.
            # "2026-01-16T00:00:00Z" — note it can be the day AFTER the ET gameDate).
            # Persisting it lets the producer-side game-start guard drop post-start
            # NHL predictions (was previously unavailable → the guard couldn't cover NHL).
            start_raw = g.get("startTimeUTC")
            game_start_utc: datetime | None = None
            if start_raw:
                try:
                    game_start_utc = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    game_start_utc = None

            games.append(
                {
                    "game_id": game_id,
                    "season": end_year,
                    "game_date": game_date,
                    "game_start_utc": game_start_utc,
                    "home_team": home_abbr,
                    "away_team": away_abbr,
                    "home_score": home_score,
                    "away_score": away_score,
                    "venue": g.get("venue", {}).get("default"),
                    "game_type": game_type,
                    "game_state": game_state,
                    "period": int(period_raw) if period_raw is not None else None,
                    "home_starter_id": None,
                    "away_starter_id": None,
                    "home_shots": int(home_sog) if home_sog is not None else None,
                    "away_shots": int(away_sog) if away_sog is not None else None,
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
        """Fetch NHL standings.

        Args:
            season: Season end year (e.g. 2026).
            as_of: Optional date for point-in-time snapshot.

        Returns:
            List of standing dicts matching ``nhl_standings`` columns.
        """
        if as_of is not None:
            raw = self._get(f"/v1/standings/{as_of.strftime('%Y-%m-%d')}")
        else:
            raw = self._get("/v1/standings/now")
        return self._parse_standings(raw, season, as_of or date.today())

    def _parse_standings(
        self,
        raw: dict[str, Any],
        season: int,
        as_of: date,
    ) -> list[dict[str, Any]]:
        """Parse ``/v1/standings`` response into flat standing dicts."""
        rows: list[dict[str, Any]] = []
        for team_rec in raw.get("standings", []):
            team_abbr = team_rec.get("teamAbbrev", {}).get("default", "UNK")
            if team_abbr not in TEAM_MAP:
                continue

            rows.append(
                {
                    "season": season,
                    "team": team_abbr,
                    "as_of_date": as_of,
                    "wins": int(team_rec.get("wins", 0)),
                    "losses": int(team_rec.get("losses", 0)),
                    "ot_losses": int(team_rec.get("otLosses", 0)),
                    "points": int(team_rec.get("points", 0)),
                    "goal_diff": int(team_rec.get("goalDifferential", 0)),
                    "division": team_rec.get("divisionAbbrev", "UNK"),
                    "conference": team_rec.get("conferenceAbbrev", "E"),
                    "games_played": int(team_rec.get("gamesPlayed", 0)),
                    "regulation_wins": int(team_rec.get("regulationWins", 0)),
                }
            )
        return rows

    # ------------------------------------------------------------------
    # Rosters
    # ------------------------------------------------------------------

    def fetch_roster(
        self,
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Fetch the roster for a team.

        Args:
            team: NHL team abbreviation (e.g. ``'TOR'``).
            season: Season end year.

        Returns:
            List of player dicts matching ``nhl_rosters`` columns.
        """
        season_str = self._season_str(season)
        raw = self._get(f"/v1/roster/{team}/{season_str}")
        return self._parse_roster(raw, team, season)

    def _parse_roster(
        self,
        raw: dict[str, Any],
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Parse ``/v1/roster/{team}/{season}`` into flat player dicts."""
        players: list[dict[str, Any]] = []
        for group_key in ("forwards", "defensemen", "goalies"):
            for entry in raw.get(group_key, []):
                pid = int(entry.get("id", 0))
                if not pid:
                    continue
                fn = entry.get("firstName", {}).get("default", "")
                ln = entry.get("lastName", {}).get("default", "")
                full_name = f"{fn} {ln}".strip()
                pos_code = entry.get("positionCode", "F")
                shoots = entry.get("shootsCatches")
                jersey = entry.get("sweaterNumber")
                players.append(
                    {
                        "season": season,
                        "team": team,
                        "player_id": pid,
                        "full_name": full_name,
                        "position": pos_code,
                        "shoots_catches": shoots,
                        "jersey_number": int(jersey) if jersey is not None else None,
                        "status": "Active",
                    }
                )
        return players

    # ------------------------------------------------------------------
    # Player stats
    # ------------------------------------------------------------------

    def fetch_goalie_stats(
        self,
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Fetch goalie stats for a team's season.

        Uses the ``/v1/club-stats/{team}/{season}/{game_type}`` endpoint.

        Args:
            team: NHL team abbreviation.
            season: Season end year.

        Returns:
            List of goalie stat dicts matching ``nhl_goalie_stats`` columns.
        """
        season_str = self._season_str(season)
        raw = self._get(f"/v1/club-stats/{team}/{season_str}/2")
        return self._parse_goalie_stats(raw, team, season)

    def _parse_goalie_stats(
        self,
        raw: dict[str, Any],
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Parse goalie stats response."""
        rows: list[dict[str, Any]] = []
        for g in raw.get("goalies", []):
            pid = int(g.get("playerId", 0))
            if not pid:
                continue
            rows.append(
                {
                    "season": season,
                    "player_id": pid,
                    "team": team,
                    "games_played": g.get("gamesPlayed"),
                    "games_started": g.get("gamesStarted"),
                    "wins": g.get("wins"),
                    "losses": g.get("losses"),
                    "ot_losses": g.get("otLosses"),
                    "save_pct": g.get("savePctg"),
                    "gaa": g.get("goalsAgainstAvg"),
                    "shutouts": g.get("shutouts"),
                    "saves": g.get("saves"),
                    "shots_against": g.get("shotsAgainst"),
                    "goals_against": g.get("goalsAgainst"),
                    "toi": g.get("timeOnIce"),
                }
            )
        return rows

    def fetch_skater_stats(
        self,
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Fetch skater stats for a team's season.

        Args:
            team: NHL team abbreviation.
            season: Season end year.

        Returns:
            List of skater stat dicts matching ``nhl_skater_stats`` columns.
        """
        season_str = self._season_str(season)
        raw = self._get(f"/v1/club-stats/{team}/{season_str}/2")
        return self._parse_skater_stats(raw, team, season)

    def _parse_skater_stats(
        self,
        raw: dict[str, Any],
        team: str,
        season: int,
    ) -> list[dict[str, Any]]:
        """Parse skater stats response."""
        rows: list[dict[str, Any]] = []
        for s in raw.get("skaters", []):
            pid = int(s.get("playerId", 0))
            if not pid:
                continue
            toi_raw = s.get("avgToi")
            toi_minutes: float | None = None
            if toi_raw is not None:
                toi_minutes = float(toi_raw) if isinstance(toi_raw, (int, float)) else None
            rows.append(
                {
                    "season": season,
                    "player_id": pid,
                    "team": team,
                    "games_played": s.get("gamesPlayed"),
                    "goals": s.get("goals"),
                    "assists": s.get("assists"),
                    "points": s.get("points"),
                    "plus_minus": s.get("plusMinus"),
                    "pim": s.get("penaltyMinutes"),
                    "shots": s.get("shots"),
                    "shooting_pct": s.get("shootingPctg"),
                    "toi_per_game": toi_minutes,
                    "pp_goals": s.get("powerPlayGoals"),
                    "sh_goals": s.get("shorthandedGoals"),
                }
            )
        return rows
