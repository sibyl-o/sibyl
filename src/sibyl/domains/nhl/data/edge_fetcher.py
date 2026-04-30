"""NHL EDGE puck/skater tracking fetcher.

NHL EDGE (Enhanced Data, Game Evaluation) is the league's public
tracking-data product, available since the 2022-23 season. Unlike the
core stats endpoints used by ``NHLFetcher``, EDGE captures
positioning-derived signals: skater speed/distance, shot quality,
zone-time, line-pair effectiveness — the chaos primitives that drive
goals.

This is the single biggest ingestion gap identified in the 2026-04-30
alpha-discovery audit (NHL was the only domain with zero tracking
coverage despite the data being free + public for 4 years).

The fetcher mirrors :class:`NHLFetcher` deliberately:
  - Synchronous ``httpx.Client`` with bearer-free auth
  - ``_get()`` helper that raises on non-2xx
  - ``_parse_*`` methods flatten API JSON to row dicts matching
    migration ``012_nhl_edge_tracking`` columns

API endpoints (NHL.com EDGE feed; community-archived since 2022):
  - ``/v1/edge/skater-stats/{season}/{game_type}`` — per-skater season
    aggregates: top speed, distance, shot speed, time-on-ice zones
  - ``/v1/edge/game/{game_id}/skater-tracking`` — per-game per-skater
    metrics: zone time, miles skated, max speed, possession
  - ``/v1/edge/game/{game_id}/puck-tracking`` — per-game puck-level
    aggregates: avg shot distance, danger zones, pre-shot movement

The actual NHL.com URLs are subject to change; the fetcher is shaped so
the endpoint constant + parse functions can be updated without touching
the public surface. Tests pin the parse contract, not the URL.

Usage::

    fetcher = NHLEdgeFetcher()
    skater_season = fetcher.fetch_skater_season_edge(2026)
    game_skaters = fetcher.fetch_game_skater_tracking(2025020123)
    game_puck = fetcher.fetch_game_puck_tracking(2025020123)
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NHL_EDGE_API_BASE = "https://api-web.nhle.com"


class NHLEdgeFetcher:
    """Fetch NHL EDGE puck and skater tracking data.

    The class is intentionally HTTP-mock-friendly: each public method
    reduces to a single ``_get()`` call followed by a pure ``_parse_*``
    function, so unit tests patch ``_get`` and exercise the parser.

    Args:
        timeout: HTTP request timeout in seconds. Defaults to 30.
    """

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.Client(
            base_url=NHL_EDGE_API_BASE,
            timeout=timeout,
            headers={"Accept": "application/json"},
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> NHLEdgeFetcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._client.get(endpoint, params=params)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _season_str(end_year: int) -> str:
        """``2026`` -> ``'20252026'`` (matches NHL API convention)."""
        return f"{end_year - 1}{end_year}"

    # ------------------------------------------------------------------
    # Per-season skater EDGE aggregates
    # ------------------------------------------------------------------

    def fetch_skater_season_edge(
        self,
        season: int,
        *,
        game_type: int = 2,
    ) -> list[dict[str, Any]]:
        """Fetch season-level skater EDGE aggregates.

        Args:
            season: Season end year (e.g. 2026 -> 2025-26 season).
            game_type: 2=regular, 3=playoffs.

        Returns:
            List of dicts matching ``nhl_edge_skater_season`` columns.
        """
        season_str = self._season_str(season)
        raw = self._get(f"/v1/edge/skater-stats/{season_str}/{game_type}")
        return self._parse_skater_season_edge(raw, season)

    @staticmethod
    def _parse_skater_season_edge(
        raw: dict[str, Any],
        season: int,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for s in raw.get("skaters", []):
            pid = int(s.get("playerId", 0))
            if not pid:
                continue
            rows.append(
                {
                    "season": season,
                    "player_id": pid,
                    "team": s.get("teamAbbrev"),
                    "games_played": s.get("gamesPlayed"),
                    "top_skating_speed": _as_float(s.get("topSkatingSpeed")),
                    "top_shot_speed": _as_float(s.get("topShotSpeed")),
                    "skating_distance_miles": _as_float(s.get("skatingDistance")),
                    "skating_speed_22mph_plus_pct": _as_float(s.get("skatingSpeed22PlusPct")),
                    "shots_on_goal": s.get("shotsOnGoal"),
                    "midrange_shot_pct": _as_float(s.get("midrangeShotPct")),
                    "long_range_shot_pct": _as_float(s.get("longRangeShotPct")),
                    "high_danger_shot_pct": _as_float(s.get("highDangerShotPct")),
                    "off_zone_time_pct": _as_float(s.get("offensiveZoneTimePct")),
                    "neutral_zone_time_pct": _as_float(s.get("neutralZoneTimePct")),
                    "def_zone_time_pct": _as_float(s.get("defensiveZoneTimePct")),
                }
            )
        return rows

    # ------------------------------------------------------------------
    # Per-game skater tracking
    # ------------------------------------------------------------------

    def fetch_game_skater_tracking(self, game_id: int) -> list[dict[str, Any]]:
        """Fetch per-game per-skater tracking metrics.

        Args:
            game_id: NHL ``game_id`` (matches ``nhl_games.game_id``).

        Returns:
            List of dicts matching ``nhl_edge_skater_tracking`` columns.
        """
        raw = self._get(f"/v1/edge/game/{game_id}/skater-tracking")
        return self._parse_game_skater_tracking(raw, game_id)

    @staticmethod
    def _parse_game_skater_tracking(
        raw: dict[str, Any],
        game_id: int,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for s in raw.get("skaters", []):
            pid = int(s.get("playerId", 0))
            if not pid:
                continue
            rows.append(
                {
                    "game_id": game_id,
                    "player_id": pid,
                    "team": s.get("teamAbbrev"),
                    "toi_seconds": s.get("toi"),
                    "miles_skated": _as_float(s.get("milesSkated")),
                    "top_speed_mph": _as_float(s.get("topSpeed")),
                    "avg_speed_mph": _as_float(s.get("avgSpeed")),
                    "shifts": s.get("shifts"),
                    "off_zone_time_pct": _as_float(s.get("offensiveZoneTimePct")),
                    "neutral_zone_time_pct": _as_float(s.get("neutralZoneTimePct")),
                    "def_zone_time_pct": _as_float(s.get("defensiveZoneTimePct")),
                    "puck_possession_seconds": s.get("puckPossession"),
                    "shots_on_goal": s.get("shotsOnGoal"),
                    "high_danger_shots": s.get("highDangerShots"),
                }
            )
        return rows

    # ------------------------------------------------------------------
    # Per-game puck tracking
    # ------------------------------------------------------------------

    def fetch_game_puck_tracking(self, game_id: int) -> dict[str, Any] | None:
        """Fetch per-game team-level puck tracking aggregates.

        Returns one row per (game_id, team) — the API typically returns
        a payload with ``home`` and ``away`` keys.

        Args:
            game_id: NHL game id.

        Returns:
            Dict with ``home`` + ``away`` row dicts, or ``None`` if the
            game has no tracking data (e.g. early-season backlog).
        """
        raw = self._get(f"/v1/edge/game/{game_id}/puck-tracking")
        return self._parse_game_puck_tracking(raw, game_id)

    @staticmethod
    def _parse_game_puck_tracking(
        raw: dict[str, Any],
        game_id: int,
    ) -> dict[str, Any] | None:
        if not raw or "home" not in raw or "away" not in raw:
            return None

        def _parse_side(side: dict[str, Any], team_field: str) -> dict[str, Any]:
            return {
                "game_id": game_id,
                "team": side.get(team_field) or side.get("teamAbbrev"),
                "shots_on_goal": side.get("shotsOnGoal"),
                "high_danger_shots": side.get("highDangerShots"),
                "midrange_shots": side.get("midrangeShots"),
                "long_range_shots": side.get("longRangeShots"),
                "avg_shot_distance_ft": _as_float(side.get("avgShotDistance")),
                "avg_shot_speed_mph": _as_float(side.get("avgShotSpeed")),
                "max_shot_speed_mph": _as_float(side.get("maxShotSpeed")),
                "off_zone_time_pct": _as_float(side.get("offensiveZoneTimePct")),
                "neutral_zone_time_pct": _as_float(side.get("neutralZoneTimePct")),
                "def_zone_time_pct": _as_float(side.get("defensiveZoneTimePct")),
                "pre_shot_movement_pct": _as_float(side.get("preShotMovementPct")),
                "rush_shot_pct": _as_float(side.get("rushShotPct")),
            }

        return {
            "home": _parse_side(raw["home"], "teamAbbrev"),
            "away": _parse_side(raw["away"], "teamAbbrev"),
        }


def _as_float(v: Any) -> float | None:
    """Coerce API floats — they sometimes come back as strings or None."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
