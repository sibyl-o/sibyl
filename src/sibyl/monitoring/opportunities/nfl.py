"""NFL opportunity scanner — stub.

V1 ships status-only. NFL is offseason from February through August so
the dashboard's offseason empty-state card is the primary v1 surface.

Full implementation follows the NHL pattern:
    - market scanner: ``sibyl.domains.nfl.market_scanner.NFLMarketScanner``
    - model: ``sibyl.domains.nfl.model.NFLPredictionModel`` (models/nfl_v4 prod)
    - reference: Odds API ``americanfootball_nfl`` H2H
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from .base import DomainStatus, EventOpportunity, OpportunityStatus
from .calendar import (
    detect_season_status,
    next_milestone,
    season_label,
    season_to_opportunity_status,
)

logger = logging.getLogger(__name__)


class NFLOpportunityScanner:
    """NFL scanner — status only in v1."""

    domain = "nfl"

    async def status(self, today: date | None = None) -> DomainStatus:
        today = today or datetime.now(UTC).date()
        last, nxt = await self._db_game_window()
        season = detect_season_status(
            "nfl", today,
            last_completed_game=last,
            next_scheduled_game=nxt,
        )
        op_status = season_to_opportunity_status(season)
        if op_status == OpportunityStatus.UNKNOWN:
            op_status = OpportunityStatus.DORMANT
        return DomainStatus(
            domain="nfl",
            status=op_status,
            season_label=season_label("nfl", season),
            next_milestone=next_milestone("nfl", today)
                if op_status == OpportunityStatus.OFFSEASON else None,
            notes="EV scoring pending — status-only in v1",
        )

    async def scan(self) -> list[EventOpportunity]:
        # TODO(opportunities/nfl): mirror NHLOpportunityScanner._score_one
        # using NFLMarketScanner + NFLPredictionModel + Odds API americanfootball_nfl.
        return []

    async def _db_game_window(self) -> tuple[date | None, date | None]:
        try:
            from sibyl.domains.nfl.db import NFLDatabase  # type: ignore[attr-defined]
        except Exception:
            # nfl-analytics provides its own DB module not always under sibyl.
            return None, None
        try:
            db = NFLDatabase()
        except Exception as exc:
            logger.debug("NFLDatabase init failed: %s", exc)
            return None, None
        last: date | None = None
        nxt: date | None = None
        try:
            df = db.fetch_dataframe(
                "SELECT MAX(game_date) AS d FROM games "
                "WHERE home_score IS NOT NULL AND away_score IS NOT NULL",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                import pandas as pd
                last = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        return last, nxt
