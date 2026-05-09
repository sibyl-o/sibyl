"""MLB opportunity scanner — stub.

V1 ships status-only (so the dashboard renders a populated MLB section
header during regular season instead of a broken empty card). Full EV
scoring follows the NHL pattern but isn't wired yet:
    - market scanner: ``sibyl.domains.mlb.market_scanner.MLBMarketScanner``
    - model: ``sibyl.domains.mlb.model.MLBPredictionModel`` (models/mlb_v3 prod)
    - reference: Odds API ``baseball_mlb`` H2H

To complete: mirror :class:`opportunities.nhl.NHLOpportunityScanner`,
swapping the domain-specific imports and team-name map. The shape of
:class:`EventOpportunity` is identical — no protocol changes needed.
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


class MLBOpportunityScanner:
    """MLB scanner — status only in v1."""

    domain = "mlb"

    async def status(self, today: date | None = None) -> DomainStatus:
        today = today or datetime.now(UTC).date()
        last, nxt = await self._db_game_window()
        season = detect_season_status(
            "mlb", today,
            last_completed_game=last,
            next_scheduled_game=nxt,
        )
        op_status = season_to_opportunity_status(season)
        if op_status == OpportunityStatus.UNKNOWN:
            op_status = OpportunityStatus.DORMANT
        return DomainStatus(
            domain="mlb",
            status=op_status,
            season_label=season_label("mlb", season),
            next_milestone=next_milestone("mlb", today)
                if op_status == OpportunityStatus.OFFSEASON else None,
            notes="EV scoring pending — status-only in v1",
        )

    async def scan(self) -> list[EventOpportunity]:
        # TODO(opportunities/mlb): mirror NHLOpportunityScanner._score_one
        # using MLBMarketScanner + MLBPredictionModel + Odds API baseball_mlb.
        return []

    async def _db_game_window(self) -> tuple[date | None, date | None]:
        try:
            from sibyl.domains.mlb.db import MLBDatabase
        except Exception:
            return None, None
        try:
            db = MLBDatabase()
        except Exception as exc:
            logger.debug("MLBDatabase init failed: %s", exc)
            return None, None
        last: date | None = None
        nxt: date | None = None
        try:
            df = db.fetch_dataframe(
                "SELECT MAX(game_date) AS d FROM mlb_games "
                "WHERE home_score IS NOT NULL AND away_score IS NOT NULL",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                import pandas as pd
                last = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        try:
            df = db.fetch_dataframe(
                "SELECT MIN(game_date) AS d FROM mlb_games "
                "WHERE game_date >= CURRENT_DATE",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                import pandas as pd
                nxt = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        return last, nxt
