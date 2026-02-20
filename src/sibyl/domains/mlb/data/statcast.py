"""Statcast data fetcher via pybaseball.

Wraps pybaseball (optional dependency) to retrieve advanced Statcast
metrics — exit velocity, barrel %, hard-hit %, xBA, xSLG, xwOBA,
launch angle, sprint speed, whiff %, and chase %.

pybaseball scrapes Baseball Savant; rate limiting is enforced to avoid
hammering the server (3-second minimum between requests).

Usage:
    fetcher = StatcastFetcher()
    batting_df = fetcher.fetch_batting_advanced(2025)
    pitching_df = fetcher.fetch_pitching_advanced(2025)
    player_df = fetcher.fetch_statcast_batter(660271, 2025)

Install optional dep:
    pip install 'sibyl[mlb]'  # or: pip install pybaseball
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

# Minimum seconds between pybaseball requests to avoid rate-limiting.
_RATE_LIMIT_SECONDS: float = 3.0

# Module-level timestamp of the last request so the limit is enforced
# across multiple calls on the same fetcher instance.
_last_request_time: float = 0.0


def _import_pybaseball() -> Any:
    """Deferred import of pybaseball.

    Returns:
        The pybaseball module.

    Raises:
        ImportError: If pybaseball is not installed.
    """
    try:
        import pybaseball  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ImportError(
            "pybaseball is required for Statcast data. "
            "Install with: pip install 'sibyl[mlb]' or pip install pybaseball"
        ) from exc
    return pybaseball


def _rate_limit() -> None:
    """Sleep if needed to honour the minimum inter-request delay."""
    global _last_request_time  # noqa: PLW0603
    elapsed = time.monotonic() - _last_request_time
    if elapsed < _RATE_LIMIT_SECONDS:
        sleep_for = _RATE_LIMIT_SECONDS - elapsed
        logger.debug("StatcastFetcher rate limit: sleeping %.2fs", sleep_for)
        time.sleep(sleep_for)
    _last_request_time = time.monotonic()


class StatcastFetcher:
    """Fetch advanced Statcast metrics via pybaseball.

    Methods silently return an empty DataFrame if pybaseball is not
    installed, rather than raising at construction time (fail-fast only
    on actual data requests).

    All methods enforce a 3-second minimum gap between API calls to
    avoid overwhelming Baseball Savant.
    """

    # ------------------------------------------------------------------
    # Season-level aggregated stats (FanGraphs-backed via pybaseball)
    # ------------------------------------------------------------------

    def fetch_batting_advanced(self, season: int, qual: int = 50) -> Any:
        """Fetch season batting leaderboard with advanced metrics.

        Args:
            season: MLB season year (e.g. 2025).
            qual: Minimum plate appearances to qualify. Defaults to 50.

        Returns:
            pandas DataFrame with per-player advanced batting stats.

        Raises:
            ImportError: If pybaseball is not installed.
        """
        pb = _import_pybaseball()
        _rate_limit()
        logger.info("Fetching batting advanced stats for season %d", season)
        df: Any = pb.batting_stats(season, qual=qual)
        return df

    def fetch_pitching_advanced(self, season: int, qual: int = 20) -> Any:
        """Fetch season pitching leaderboard with advanced metrics.

        Args:
            season: MLB season year (e.g. 2025).
            qual: Minimum innings pitched to qualify. Defaults to 20.

        Returns:
            pandas DataFrame with per-player advanced pitching stats.

        Raises:
            ImportError: If pybaseball is not installed.
        """
        pb = _import_pybaseball()
        _rate_limit()
        logger.info("Fetching pitching advanced stats for season %d", season)
        df: Any = pb.pitching_stats(season, qual=qual)
        return df

    # ------------------------------------------------------------------
    # Player-level Statcast data (Baseball Savant pitch-by-pitch)
    # ------------------------------------------------------------------

    def fetch_statcast_batter(self, player_id: int, season: int) -> Any:
        """Fetch pitch-level Statcast data for a single batter.

        Args:
            player_id: MLB Stats API player ID (= MLBAM ID used by Savant).
            season: Season year.

        Returns:
            pandas DataFrame of Statcast pitches where batter == player_id.

        Raises:
            ImportError: If pybaseball is not installed.
        """
        pb = _import_pybaseball()
        _rate_limit()
        start_dt = f"{season}-03-01"
        end_dt = f"{season}-11-30"
        logger.info(
            "Fetching Statcast batter data for player %d, season %d",
            player_id,
            season,
        )
        df: Any = pb.statcast_batter(start_dt, end_dt, player_id=player_id)
        return df

    def fetch_statcast_pitcher(self, player_id: int, season: int) -> Any:
        """Fetch pitch-level Statcast data for a single pitcher.

        Args:
            player_id: MLB Stats API player ID (= MLBAM ID used by Savant).
            season: Season year.

        Returns:
            pandas DataFrame of Statcast pitches thrown by player_id.

        Raises:
            ImportError: If pybaseball is not installed.
        """
        pb = _import_pybaseball()
        _rate_limit()
        start_dt = f"{season}-03-01"
        end_dt = f"{season}-11-30"
        logger.info(
            "Fetching Statcast pitcher data for player %d, season %d",
            player_id,
            season,
        )
        df: Any = pb.statcast_pitcher(start_dt, end_dt, player_id=player_id)
        return df
