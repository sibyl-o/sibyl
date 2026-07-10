"""NFL odds ingestion from The Odds API.

Fetches spreads, totals, and moneyline odds for upcoming NFL games,
stores them in the odds_history table with full bookmaker tracking.

API Documentation: https://the-odds-api.com/liveapi/guides/v4/

Environment:
    ODDS_API_KEY - API key from https://the-odds-api.com
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from sibyl.monitoring.opportunities.odds_budget import OddsBudget, odds_request_cost

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"


def _quota_header_int(resp: httpx.Response, name: str) -> int | None:
    """Parse an integer Odds API quota header (``x-requests-*``), or None."""
    raw = resp.headers.get(name)
    if raw is None:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


SPORT = "americanfootball_nfl"
DEFAULT_BOOKMAKERS = ["draftkings", "fanduel", "betmgm", "caesars", "pinnacle"]
# spreads + totals ONLY (no h2h): live odds calls bill per market per region
# and h2h feeds no consumer — the NFL market features read home_spread/
# over_under only, and closing moneylines arrive free via nflverse in
# games.home/away_moneyline. Cuts the 15-min in-season scraper's credit
# burn by a third (see backfill_odds.DEFAULT_MARKETS for the audit trail).
DEFAULT_MARKETS = ["spreads", "totals"]

# Odds API full team name → nflreadr abbreviation
ODDS_API_TEAM_MAP: dict[str, str] = {
    "Arizona Cardinals": "ARI",
    "Atlanta Falcons": "ATL",
    "Baltimore Ravens": "BAL",
    "Buffalo Bills": "BUF",
    "Carolina Panthers": "CAR",
    "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN",
    "Cleveland Browns": "CLE",
    "Dallas Cowboys": "DAL",
    "Denver Broncos": "DEN",
    "Detroit Lions": "DET",
    "Green Bay Packers": "GB",
    "Houston Texans": "HOU",
    "Indianapolis Colts": "IND",
    "Jacksonville Jaguars": "JAX",
    "Kansas City Chiefs": "KC",
    "Las Vegas Raiders": "LV",
    "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LAR",
    "Miami Dolphins": "MIA",
    "Minnesota Vikings": "MIN",
    "New England Patriots": "NE",
    "New Orleans Saints": "NO",
    "New York Giants": "NYG",
    "New York Jets": "NYJ",
    "Philadelphia Eagles": "PHI",
    "Pittsburgh Steelers": "PIT",
    "San Francisco 49ers": "SF",
    "Seattle Seahawks": "SEA",
    "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans": "TEN",
    "Washington Commanders": "WAS",
}

# NFL regular season approximate start dates (Week 1 Thursday)
NFL_SEASON_START = {
    2018: "2018-09-06",
    2019: "2019-09-05",
    2020: "2020-09-10",
    2021: "2021-09-09",
    2022: "2022-09-08",
    2023: "2023-09-07",
    2024: "2024-09-05",
    2025: "2025-09-04",
}


@dataclass
class OddsConfig:
    """Configuration for The Odds API client."""

    api_key: str = ""
    base_url: str = ODDS_API_BASE
    sport: str = SPORT
    bookmakers: list[str] = field(default_factory=lambda: list(DEFAULT_BOOKMAKERS))
    markets: list[str] = field(default_factory=lambda: list(DEFAULT_MARKETS))
    timeout: float = 30.0

    @classmethod
    def from_env(cls) -> OddsConfig:
        """Create config from environment variables."""
        return cls(api_key=os.getenv("ODDS_API_KEY", ""))


class OddsIngester:
    """Fetch NFL odds from The Odds API and store in odds_history."""

    def __init__(
        self,
        config: OddsConfig | None = None,
        db: Any = None,
        budget: OddsBudget | None = None,
    ) -> None:
        self.config = config or OddsConfig.from_env()
        self.db = db
        self._client: httpx.AsyncClient | None = None
        self._budget = budget

    def _ensure_budget(self) -> OddsBudget:
        """Lazily create the shared monthly-budget pacer (one per ingester)."""
        if self._budget is None:
            self._budget = OddsBudget.from_env()
        return self._budget

    def _validate_api_key(self) -> None:
        """Raise ValueError if API key is not configured."""
        if not self.config.api_key:
            raise ValueError(
                "ODDS_API_KEY is required. Set the ODDS_API_KEY environment "
                "variable or pass api_key to OddsConfig."
            )

    async def _get_client(self) -> httpx.AsyncClient:
        """Return a shared async HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={"User-Agent": "Sibyl-NFL/1.0"},
                timeout=httpx.Timeout(self.config.timeout),
            )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def fetch_events(self) -> list[dict[str, Any]]:
        """Fetch upcoming NFL events.

        Returns:
            List of event dicts with keys: id, sport_key, commence_time,
            home_team, away_team.
        """
        self._validate_api_key()
        client = await self._get_client()

        url = f"{self.config.base_url}/sports/{self.config.sport}/events"
        params: dict[str, str] = {
            "apiKey": self.config.api_key,
            "dateFormat": "iso",
        }

        try:
            response = await client.get(url, params=params)
            response.raise_for_status()

            events: list[dict[str, Any]] = response.json()
            logger.info("Fetched %d upcoming NFL events", len(events))

            # Track API quota
            remaining = response.headers.get("x-requests-remaining")
            if remaining is not None:
                logger.debug(
                    "API requests remaining: %s (used: %s)",
                    remaining,
                    response.headers.get("x-requests-used"),
                )

            return events

        except httpx.HTTPStatusError as exc:
            logger.warning(
                "HTTP %d fetching events: %s",
                exc.response.status_code,
                exc.response.text[:200],
            )
            return []
        except httpx.RequestError as exc:
            logger.warning("Request error fetching events: %s", exc)
            return []

    async def fetch_bulk_odds(self) -> list[dict[str, Any]]:
        """Fetch odds for ALL upcoming games in ONE request (featured-odds endpoint).

        Returns a list of event dicts, each carrying both the event metadata
        (id/home_team/away_team/commence_time) and nested ``bookmakers``/
        ``markets``. Costs ``regions × markets`` credits TOTAL (3 for us ×
        spreads,totals,h2h) — NOT per game — making it ~16× cheaper than the
        per-event ``/events/{id}/odds`` loop this replaced.

        Budget-gated: returns ``[]`` (and skips the call) when the shared
        monthly pacer says we're out of pace/quota.
        """
        self._validate_api_key()
        budget = self._ensure_budget()
        cost = odds_request_cost("us", ",".join(self.config.markets))
        allowed, reason = budget.can_spend(cost)
        if not allowed:
            logger.warning("Odds API budget gate — NFL odds ingest skipped: %s", reason)
            return []

        client = await self._get_client()
        url = f"{self.config.base_url}/sports/{self.config.sport}/odds"
        params: dict[str, str] = {
            "apiKey": self.config.api_key,
            "regions": "us",
            "markets": ",".join(self.config.markets),
            "bookmakers": ",".join(self.config.bookmakers),
            "oddsFormat": "american",
            "dateFormat": "iso",
        }

        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 429):
                budget.mark_exhausted()
            logger.warning(
                "HTTP %d fetching bulk odds: %s",
                exc.response.status_code,
                exc.response.text[:200],
            )
            return []
        except httpx.RequestError as exc:
            logger.warning("Request error fetching bulk odds: %s", exc)
            return []

        budget.record(
            remaining=_quota_header_int(response, "x-requests-remaining"),
            used=_quota_header_int(response, "x-requests-used"),
            cost_spent=cost,
        )
        data = response.json()
        if not isinstance(data, list):
            logger.warning("Bulk odds endpoint returned non-list")
            return []
        logger.info("Fetched bulk odds for %d events (cost %d credits)", len(data), cost)
        return data

    async def fetch_odds(self, event_id: str) -> dict[str, Any]:
        """Fetch odds for a specific event.

        Args:
            event_id: The Odds API event identifier.

        Returns:
            Event dict with nested bookmakers and markets, or empty dict
            on error.
        """
        self._validate_api_key()
        client = await self._get_client()

        url = f"{self.config.base_url}/sports/{self.config.sport}/events/{event_id}/odds"
        params: dict[str, str] = {
            "apiKey": self.config.api_key,
            "regions": "us",
            "markets": ",".join(self.config.markets),
            "bookmakers": ",".join(self.config.bookmakers),
            "oddsFormat": "american",
            "dateFormat": "iso",
        }

        try:
            response = await client.get(url, params=params)
            response.raise_for_status()

            data: dict[str, Any] = response.json()
            logger.debug(
                "Fetched odds for event %s (%d bookmakers)",
                event_id,
                len(data.get("bookmakers", [])),
            )
            return data

        except httpx.HTTPStatusError as exc:
            logger.warning(
                "HTTP %d fetching odds for %s: %s",
                exc.response.status_code,
                event_id,
                exc.response.text[:200],
            )
            return {}
        except httpx.RequestError as exc:
            logger.warning("Request error fetching odds for %s: %s", event_id, exc)
            return {}

    def _resolve_game_id(self, event: dict[str, Any]) -> str:
        """Resolve Odds API event to nflreadr game_id via (home, away, date).

        Falls back to the Odds API event UUID if no DB match is found.
        """
        fallback: str = str(event.get("id", ""))

        if self.db is None:
            return fallback

        home_full = str(event.get("home_team", ""))
        away_full = str(event.get("away_team", ""))
        home_abbr = ODDS_API_TEAM_MAP.get(home_full)
        away_abbr = ODDS_API_TEAM_MAP.get(away_full)

        if not home_abbr or not away_abbr:
            logger.warning("Unknown team name(s): %r / %r", home_full, away_full)
            return fallback

        commence = str(event.get("commence_time", ""))
        if not commence:
            return fallback

        # Match on team pair + kickoff date (±1 day for timezone edge cases)
        query = """
            SELECT game_id FROM games
            WHERE home_team = %s AND away_team = %s
              AND kickoff::date BETWEEN (%s::date - INTERVAL '1 day')
                                    AND (%s::date + INTERVAL '1 day')
            LIMIT 1
        """
        try:
            result = self.db.fetch_one(query, (home_abbr, away_abbr, commence, commence))
            if result:
                return str(result[0])
        except Exception:
            logger.debug("Game ID resolution query failed", exc_info=True)

        logger.debug("No game_id match for %s @ %s on %s", away_abbr, home_abbr, commence)
        return fallback

    def _parse_odds_rows(
        self,
        event: dict[str, Any],
        odds_data: dict[str, Any],
        captured_at: datetime,
    ) -> list[dict[str, Any]]:
        """Parse API response into rows matching the odds_history schema.

        Each row corresponds to one (captured_at, game_id, bookmaker, market_type)
        combination.
        """
        rows: list[dict[str, Any]] = []
        game_id = self._resolve_game_id(event)
        bookmakers = odds_data.get("bookmakers", [])

        for book in bookmakers:
            bookmaker_key = book.get("key", "")
            last_update = book.get("last_update")

            for market in book.get("markets", []):
                market_key = market.get("key", "")
                outcomes = {o["name"]: o for o in market.get("outcomes", [])}

                row: dict[str, Any] = {
                    "captured_at": captured_at,
                    "game_id": game_id,
                    "bookmaker": bookmaker_key,
                    "market_type": market_key,
                    "last_update": last_update,
                    # Defaults
                    "home_spread": None,
                    "away_spread": None,
                    "home_spread_price": None,
                    "away_spread_price": None,
                    "over_under": None,
                    "over_price": None,
                    "under_price": None,
                    "home_moneyline": None,
                    "away_moneyline": None,
                }

                home_team = event.get("home_team", "")
                away_team = event.get("away_team", "")

                if market_key == "spreads":
                    home_out = outcomes.get(home_team, {})
                    away_out = outcomes.get(away_team, {})
                    row["home_spread"] = home_out.get("point")
                    row["away_spread"] = away_out.get("point")
                    row["home_spread_price"] = home_out.get("price")
                    row["away_spread_price"] = away_out.get("price")

                elif market_key == "totals":
                    over_out = outcomes.get("Over", {})
                    under_out = outcomes.get("Under", {})
                    row["over_under"] = over_out.get("point")
                    row["over_price"] = over_out.get("price")
                    row["under_price"] = under_out.get("price")

                elif market_key == "h2h":
                    home_out = outcomes.get(home_team, {})
                    away_out = outcomes.get(away_team, {})
                    row["home_moneyline"] = home_out.get("price")
                    row["away_moneyline"] = away_out.get("price")

                rows.append(row)

        return rows

    async def ingest(self, season: int, week: int) -> int:
        """Fetch and store odds for all upcoming events.

        Args:
            season: NFL season year (for logging/filtering).
            week: NFL week number (for logging/filtering).

        Returns:
            Count of odds_history records stored.
        """
        self._validate_api_key()
        captured_at = datetime.now(UTC)

        # One bulk call returns every upcoming game with nested odds (3 credits
        # total) instead of fetch_events + a per-event loop (3 × N_games).
        events = await self.fetch_bulk_odds()
        if not events:
            logger.info("No events found for season=%d week=%d", season, week)
            return 0

        total_rows = 0
        for item in events:
            if not item.get("id"):
                continue
            # Each bulk item carries both the event metadata and its bookmakers,
            # so it serves as both the `event` and `odds_data` arguments.
            rows = self._parse_odds_rows(item, item, captured_at)
            total_rows += len(rows)

            if self.db is not None and rows:
                self._store_odds_rows(rows)

        logger.info(
            "Ingested %d odds records for season=%d week=%d",
            total_rows,
            season,
            week,
        )
        return total_rows

    def _store_odds_rows(self, rows: list[dict[str, Any]]) -> None:
        """Upsert odds rows into odds_history via the DB handle."""
        if self.db is None:
            return

        query = """
            INSERT INTO odds_history (
                captured_at, game_id, bookmaker, market_type,
                home_spread, away_spread, home_spread_price, away_spread_price,
                over_under, over_price, under_price,
                home_moneyline, away_moneyline, last_update
            ) VALUES (
                %(captured_at)s, %(game_id)s, %(bookmaker)s, %(market_type)s,
                %(home_spread)s, %(away_spread)s,
                %(home_spread_price)s, %(away_spread_price)s,
                %(over_under)s, %(over_price)s, %(under_price)s,
                %(home_moneyline)s, %(away_moneyline)s, %(last_update)s
            )
            ON CONFLICT (captured_at, game_id, bookmaker, market_type)
            DO UPDATE SET
                home_spread = EXCLUDED.home_spread,
                away_spread = EXCLUDED.away_spread,
                home_spread_price = EXCLUDED.home_spread_price,
                away_spread_price = EXCLUDED.away_spread_price,
                over_under = EXCLUDED.over_under,
                over_price = EXCLUDED.over_price,
                under_price = EXCLUDED.under_price,
                home_moneyline = EXCLUDED.home_moneyline,
                away_moneyline = EXCLUDED.away_moneyline,
                last_update = EXCLUDED.last_update
        """
        try:
            for row in rows:
                self.db.execute(query, row)
        except Exception:
            logger.exception("Error storing odds rows")

    async def fetch_historical_odds(self, date: str) -> list[dict[str, Any]]:
        """Fetch historical odds snapshot for a given date.

        Args:
            date: ISO date string (YYYY-MM-DD) for the historical snapshot.

        Returns:
            List of event dicts from the historical endpoint, or empty list
            on error.
        """
        self._validate_api_key()
        # Historical endpoints cost 10× the usual (regions × markets × 10), so a
        # multi-season backfill can drain a whole free-tier month in a few calls.
        budget = self._ensure_budget()
        cost = 10 * odds_request_cost("us", ",".join(self.config.markets))
        allowed, reason = budget.can_spend(cost)
        if not allowed:
            logger.warning(
                "Odds API budget gate — historical odds for %s skipped: %s", date, reason
            )
            return []
        client = await self._get_client()

        url = f"{self.config.base_url}/historical/sports/{self.config.sport}/odds"
        params: dict[str, str] = {
            "apiKey": self.config.api_key,
            "regions": "us",
            "markets": ",".join(self.config.markets),
            "bookmakers": ",".join(self.config.bookmakers),
            "oddsFormat": "american",
            "dateFormat": "iso",
            "date": f"{date}T12:00:00Z",
        }

        try:
            response = await client.get(url, params=params)
            response.raise_for_status()

            budget.record(
                remaining=_quota_header_int(response, "x-requests-remaining"),
                used=_quota_header_int(response, "x-requests-used"),
                cost_spent=cost,
            )
            payload: dict[str, Any] = response.json()
            return list(payload.get("data", []))

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 429):
                budget.mark_exhausted()
            logger.warning(
                "HTTP %d fetching historical odds for %s: %s",
                exc.response.status_code,
                date,
                exc.response.text[:200],
            )
            return []
        except httpx.RequestError as exc:
            logger.warning("Request error fetching historical odds for %s: %s", date, exc)
            return []

    def _parse_historical_rows(
        self,
        events: list[dict[str, Any]],
        market_type_label: str,
        captured_at: datetime,
    ) -> list[dict[str, Any]]:
        """Parse historical API events into rows matching odds_history schema.

        Unlike ``_parse_odds_rows`` which creates one row per market, this
        method consolidates all market types (spreads, totals, h2h) into a
        single row per bookmaker per event.

        Args:
            events: List of event dicts from the historical endpoint.
            market_type_label: Label for this snapshot ('opening' or 'closing').
            captured_at: Timestamp for the captured_at column.

        Returns:
            List of dicts ready for ``_store_odds_rows``.
        """
        rows: list[dict[str, Any]] = []

        for event in events:
            game_id = self._resolve_game_id(event)
            home_team = event.get("home_team", "")
            away_team = event.get("away_team", "")

            for book in event.get("bookmakers", []):
                bookmaker_key = book.get("key", "")
                last_update = book.get("last_update")

                row: dict[str, Any] = {
                    "captured_at": captured_at,
                    "game_id": game_id,
                    "bookmaker": bookmaker_key,
                    "market_type": market_type_label,
                    "last_update": last_update,
                    "home_spread": None,
                    "away_spread": None,
                    "home_spread_price": None,
                    "away_spread_price": None,
                    "over_under": None,
                    "over_price": None,
                    "under_price": None,
                    "home_moneyline": None,
                    "away_moneyline": None,
                }

                for market in book.get("markets", []):
                    market_key = market.get("key", "")
                    outcomes = {o["name"]: o for o in market.get("outcomes", [])}

                    if market_key == "spreads":
                        home_out = outcomes.get(home_team, {})
                        away_out = outcomes.get(away_team, {})
                        row["home_spread"] = home_out.get("point")
                        row["away_spread"] = away_out.get("point")
                        row["home_spread_price"] = home_out.get("price")
                        row["away_spread_price"] = away_out.get("price")

                    elif market_key == "totals":
                        over_out = outcomes.get("Over", {})
                        under_out = outcomes.get("Under", {})
                        row["over_under"] = over_out.get("point")
                        row["over_price"] = over_out.get("price")
                        row["under_price"] = under_out.get("price")

                    elif market_key == "h2h":
                        home_out = outcomes.get(home_team, {})
                        away_out = outcomes.get(away_team, {})
                        row["home_moneyline"] = home_out.get("price")
                        row["away_moneyline"] = away_out.get("price")

                rows.append(row)

        return rows

    async def backfill_historical(
        self,
        seasons: list[int],
        *,
        games_df: Any = None,
    ) -> int:
        """Backfill opening and closing odds for historical games.

        For each game, fetches two snapshots:
        - **Opening**: 7 days before kickoff
        - **Closing**: 1 day before kickoff

        Uses a ``dates_fetched`` set to avoid duplicate API calls for dates
        that cover multiple games (e.g., same-week matchups).

        Args:
            seasons: List of NFL season years to backfill.
            games_df: Optional DataFrame with columns ``game_id``,
                ``gameday`` (date-like). If *None*, games are queried
                from the database.

        Returns:
            Total count of odds_history records stored.
        """
        import pandas as pd

        if games_df is None and self.db is not None:
            query = """
                SELECT game_id, kickoff::date as gameday, season
                FROM games
                WHERE season = ANY(%s)
                  AND game_type = 'REG'
                  AND kickoff IS NOT NULL
                ORDER BY kickoff
            """
            games_df = self.db.fetch_dataframe(query, (seasons,))
        elif games_df is None:
            logger.warning("No games_df provided and no DB connection")
            return 0

        dates_fetched: set[str] = set()
        total_rows = 0

        for _, game in games_df.iterrows():
            kickoff = pd.Timestamp(game["gameday"])

            for label, delta_days in [("opening", 7), ("closing", 1)]:
                snapshot_date = (kickoff - timedelta(days=delta_days)).strftime("%Y-%m-%d")

                if snapshot_date in dates_fetched:
                    continue
                dates_fetched.add(snapshot_date)

                captured_at = datetime.fromisoformat(f"{snapshot_date}T12:00:00+00:00")

                events = await self.fetch_historical_odds(snapshot_date)
                if not events:
                    await asyncio.sleep(1.0)
                    continue

                rows = self._parse_historical_rows(events, label, captured_at)
                total_rows += len(rows)

                if self.db is not None and rows:
                    self._store_odds_rows(rows)

                logger.debug(
                    "Backfilled %d %s odds rows for %s",
                    len(rows),
                    label,
                    snapshot_date,
                )

                # Rate-limit between requests
                await asyncio.sleep(1.0)

        logger.info(
            "Historical backfill complete: %d total rows across seasons %s",
            total_rows,
            seasons,
        )
        return total_rows
