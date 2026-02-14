"""NFL QBR ingestion from ESPN public API.

Fetches weekly ESPN Total QBR data for NFL quarterbacks and stores
results in the espn_qbr table. No API key required.

ESPN QBR (0-100 scale) accounts for game context, clutch plays, and
EPA, making it more predictive than traditional passer rating.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ESPN_QBR_URL = (
    "https://site.web.api.espn.com/apis/fitt/v3/sports/football/nfl/qbr"
)


class QBRIngester:
    """Fetch ESPN QBR data and store in the espn_qbr table."""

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

    async def fetch_qbr(self, season: int, week: int) -> list[dict[str, Any]]:
        """Fetch QBR data from ESPN.

        Args:
            season: NFL season year.
            week: NFL week number.

        Returns:
            List of dicts with keys matching the espn_qbr schema:
            player_id, season, game_week, season_type, name_display,
            team_abb, qbr_total, pts_added, qb_plays, etc.
        """
        client = await self._get_client()
        params: dict[str, str | int] = {
            "season": season,
            "week": week,
            "seasontype": 2,  # Regular season
        }

        try:
            response = await client.get(ESPN_QBR_URL, params=params)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "HTTP %d fetching QBR: %s",
                exc.response.status_code,
                exc.response.text[:200],
            )
            return []
        except httpx.RequestError as exc:
            logger.warning("Request error fetching QBR: %s", exc)
            return []

        return self._parse_qbr_response(data, season, week)

    def _parse_qbr_response(
        self, data: dict[str, Any], season: int, week: int
    ) -> list[dict[str, Any]]:
        """Parse ESPN QBR API response into rows matching espn_qbr schema."""
        rows: list[dict[str, Any]] = []

        # ESPN QBR API nests athletes under categories or at top level
        athletes = data.get("athletes", [])
        if not athletes:
            # Try alternate response shapes
            categories = data.get("categories", [])
            for cat in categories:
                athletes.extend(cat.get("athletes", []))

        for athlete_entry in athletes:
            athlete = athlete_entry.get("athlete", {})
            player_id = str(athlete.get("id", ""))
            name_display = athlete.get("displayName", "")

            # Team info
            team_obj = athlete_entry.get("team", athlete.get("team", {}))
            team_abb = team_obj.get("abbreviation", "")

            # QBR categories (the API nests stats in categories)
            categories = athlete_entry.get("categories", [])
            qbr_total: float | None = None
            qbr_raw: float | None = None
            pts_added: float | None = None
            epa_total: float | None = None
            qb_plays: int | None = None
            pass_val: float | None = None
            run_val: float | None = None
            sack_val: float | None = None
            penalty_val: float | None = None
            exp_sack_val: float | None = None
            rank: int | None = None
            qualified: bool = False

            for cat in categories:
                cat_name = cat.get("name", "")
                cat_value = cat.get("totals", [None])[0] if cat.get("totals") else None

                if cat_value is None:
                    continue

                try:
                    if cat_name == "qbr":
                        qbr_total = float(cat_value)
                    elif cat_name == "qbRaw":
                        qbr_raw = float(cat_value)
                    elif cat_name == "ptsAdded" or cat_name == "pts_added":
                        pts_added = float(cat_value)
                    elif cat_name == "epa" or cat_name == "epaTotal":
                        epa_total = float(cat_value)
                    elif cat_name == "qbPlays" or cat_name == "plays":
                        qb_plays = int(float(cat_value))
                    elif cat_name == "pass":
                        pass_val = float(cat_value)
                    elif cat_name == "run":
                        run_val = float(cat_value)
                    elif cat_name == "sack":
                        sack_val = float(cat_value)
                    elif cat_name == "penalty":
                        penalty_val = float(cat_value)
                    elif cat_name == "expSack" or cat_name == "exp_sack":
                        exp_sack_val = float(cat_value)
                    elif cat_name == "rank":
                        rank = int(float(cat_value))
                except (ValueError, TypeError):
                    logger.debug("Could not parse %s=%s", cat_name, cat_value)

            # Qualified flag: typically >=20 action plays
            qualified = bool(athlete_entry.get("qualified", False))

            if not player_id:
                continue

            rows.append(
                {
                    "player_id": player_id,
                    "season": season,
                    "game_week": week,
                    "season_type": "Regular",
                    "name_display": name_display,
                    "team_abb": team_abb,
                    "qbr_total": qbr_total,
                    "qbr_raw": qbr_raw,
                    "rank": rank,
                    "qualified": qualified,
                    "pts_added": pts_added,
                    "epa_total": epa_total,
                    "qb_plays": qb_plays,
                    "pass": pass_val,
                    "run": run_val,
                    "sack": sack_val,
                    "penalty": penalty_val,
                    "exp_sack": exp_sack_val,
                }
            )

        logger.info("Parsed %d QBR records for season=%d week=%d", len(rows), season, week)
        return rows

    async def ingest(self, season: int, week: int) -> int:
        """Fetch and store QBR data. Returns count of records stored.

        Args:
            season: NFL season year.
            week: NFL week number.

        Returns:
            Count of QBR records upserted.
        """
        rows = await self.fetch_qbr(season, week)
        if not rows:
            logger.info("No QBR data for season=%d week=%d", season, week)
            return 0

        stored = 0
        for row in rows:
            if self.db is not None:
                self._upsert_qbr(row)
            stored += 1

        logger.info(
            "Stored %d QBR records for season=%d week=%d",
            stored,
            season,
            week,
        )
        return stored

    async def backfill(self, start_season: int, end_season: int) -> int:
        """Backfill QBR data across multiple seasons and weeks.

        Args:
            start_season: First season to backfill.
            end_season: Last season to backfill (inclusive).

        Returns:
            Total count of QBR records stored.
        """
        total = 0
        for season in range(start_season, end_season + 1):
            max_week = 18 if season >= 2021 else 17
            for week in range(1, max_week + 1):
                count = await self.ingest(season, week)
                total += count
        return total

    def _upsert_qbr(self, row: dict[str, Any]) -> None:
        """Upsert a single QBR row into espn_qbr."""
        if self.db is None:
            return

        query = """
            INSERT INTO espn_qbr (
                player_id, season, game_week, season_type,
                name_display, team_abb,
                qbr_total, qbr_raw, rank, qualified,
                pts_added, epa_total, qb_plays,
                pass, run, sack, penalty, exp_sack,
                updated_at
            ) VALUES (
                %(player_id)s, %(season)s, %(game_week)s, %(season_type)s,
                %(name_display)s, %(team_abb)s,
                %(qbr_total)s, %(qbr_raw)s, %(rank)s, %(qualified)s,
                %(pts_added)s, %(epa_total)s, %(qb_plays)s,
                %(pass)s, %(run)s, %(sack)s, %(penalty)s, %(exp_sack)s,
                NOW()
            )
            ON CONFLICT (player_id, season, game_week, season_type)
            DO UPDATE SET
                name_display = EXCLUDED.name_display,
                team_abb = EXCLUDED.team_abb,
                qbr_total = EXCLUDED.qbr_total,
                qbr_raw = EXCLUDED.qbr_raw,
                rank = EXCLUDED.rank,
                qualified = EXCLUDED.qualified,
                pts_added = EXCLUDED.pts_added,
                epa_total = EXCLUDED.epa_total,
                qb_plays = EXCLUDED.qb_plays,
                pass = EXCLUDED.pass,
                run = EXCLUDED.run,
                sack = EXCLUDED.sack,
                penalty = EXCLUDED.penalty,
                exp_sack = EXCLUDED.exp_sack,
                updated_at = NOW()
        """
        try:
            self.db.execute(query, row)
        except Exception:
            logger.exception(
                "Error upserting QBR for player %s",
                row.get("player_id"),
            )
