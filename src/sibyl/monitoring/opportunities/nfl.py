"""NFL opportunity scanner — Kalshi NFL contracts × nfl_v4 model × sportsbook consensus.

Mirrors :class:`opportunities.nhl.NHLOpportunityScanner` and
:class:`opportunities.mlb.MLBOpportunityScanner`. NFL is offseason from
February through August so during that window the scan returns an empty
list — the dashboard's offseason empty-state card surfaces the next
milestone instead of a broken table.

When KXNFL or KXNFLGAME markets become active (preseason / regular season),
this scanner picks them up automatically without code changes: same fetch
loop, same parser-driven dispatch, same scoring path.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Any

import httpx

from sibyl.domains.nfl.parser import NFLContractParser
from sibyl.exchanges.kalshi.schemas import market_count_field

from .base import (
    DomainStatus,
    EventOpportunity,
    OpportunityStatus,
    compute_edges,
)
from .calendar import (
    _et_today,
    detect_season_status,
    next_milestone,
    season_label,
    season_to_opportunity_status,
)
from .odds_client import GameOdds, OddsClient, SportKey

logger = logging.getLogger(__name__)

_KALSHI_PUBLIC_BASE = "https://api.elections.kalshi.com/trade-api/v2"
_NFL_SERIES_TICKERS = ("KXNFLGAME", "KXNFL")

# Kalshi NFL team codes → The Odds API full team names. Reused from
# ``sibyl.domains.nfl.ingestion.odds_ingest.ODDS_API_TEAM_MAP`` (inverted).
_KALSHI_TO_ODDS: dict[str, str] = {
    "ARI": "Arizona Cardinals",
    "ATL": "Atlanta Falcons",
    "BAL": "Baltimore Ravens",
    "BUF": "Buffalo Bills",
    "CAR": "Carolina Panthers",
    "CHI": "Chicago Bears",
    "CIN": "Cincinnati Bengals",
    "CLE": "Cleveland Browns",
    "DAL": "Dallas Cowboys",
    "DEN": "Denver Broncos",
    "DET": "Detroit Lions",
    "GB": "Green Bay Packers",
    "HOU": "Houston Texans",
    "IND": "Indianapolis Colts",
    "JAX": "Jacksonville Jaguars",
    "KC": "Kansas City Chiefs",
    "LV": "Las Vegas Raiders",
    "LAC": "Los Angeles Chargers",
    "LAR": "Los Angeles Rams",
    "MIA": "Miami Dolphins",
    "MIN": "Minnesota Vikings",
    "NE": "New England Patriots",
    "NO": "New Orleans Saints",
    "NYG": "New York Giants",
    "NYJ": "New York Jets",
    "PHI": "Philadelphia Eagles",
    "PIT": "Pittsburgh Steelers",
    "SF": "San Francisco 49ers",
    "SEA": "Seattle Seahawks",
    "TB": "Tampa Bay Buccaneers",
    "TEN": "Tennessee Titans",
    "WAS": "Washington Commanders",
}


class NFLOpportunityScanner:
    """NFL Kalshi opportunity scanner.

    Scope notes for v1:
    - Fully implemented; no NFL game-level model exists at the per-game
      level the way NHL/MLB have, so game predictions go through whatever
      ``NFLPredictionModel.predict_full`` returns (which is uniform 0.5
      for unknown contract types and uses the trained classifier for
      ``win``).
    - During offseason (Feb-Aug), Kalshi has zero NFL markets open and
      the scan returns []. The dashboard's empty-state card handles
      this with a "next: Regular season · Sept 4" milestone.
    """

    domain = "nfl"

    def __init__(
        self,
        *,
        model_dir: str = "models/nfl_v4",
        odds_client: OddsClient | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._odds_client = odds_client
        self._model: Any = None
        self._parser = NFLContractParser()

    async def status(self, today: date | None = None) -> DomainStatus:
        today = today or _et_today()
        last, nxt = await self._db_game_window()
        season = detect_season_status(
            "nfl",
            today,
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
            if op_status == OpportunityStatus.OFFSEASON
            else None,
        )

    async def scan(self) -> list[EventOpportunity]:
        try:
            raw_markets = await self._fetch_open_kalshi_markets()
        except Exception as exc:
            logger.warning("NFL Kalshi public REST failed: %s", exc)
            return []
        if not raw_markets:
            return []

        try:
            self._ensure_model()
        except Exception as exc:
            logger.warning("NFL model load failed: %s", exc)
            self._model = None
        odds_lookup = await self._fetch_odds()

        out: list[EventOpportunity] = []
        for raw in raw_markets:
            opp = self._score_one(raw, odds_lookup)
            if opp is not None:
                out.append(opp)
        return out

    async def _fetch_open_kalshi_markets(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(
            headers={"User-Agent": "Sibyl-Sports/1.0"},
            timeout=httpx.Timeout(20.0),
        ) as client:
            for series in _NFL_SERIES_TICKERS:
                cursor: str | None = None
                while True:
                    params: dict[str, str] = {
                        "series_ticker": series,
                        "status": "open",
                        "limit": "200",
                    }
                    if cursor:
                        params["cursor"] = cursor
                    r = await client.get(f"{_KALSHI_PUBLIC_BASE}/markets", params=params)
                    r.raise_for_status()
                    j = r.json()
                    for m in j.get("markets", []):
                        ticker = str(m.get("ticker", ""))
                        if not ticker or ticker in seen:
                            continue
                        seen.add(ticker)
                        out.append(m)
                    cursor = j.get("cursor") or None
                    if not cursor:
                        break
        return out

    def _score_one(
        self,
        market: dict[str, Any],
        odds_lookup: dict[tuple[str, str], GameOdds],
    ) -> EventOpportunity | None:
        ticker = str(market.get("ticker", ""))
        if not self._parser.can_handle(ticker):
            return None
        meta = self._parser.parse(ticker)
        if meta is None:
            return None

        yes_ask = self._to_int_cents(market.get("yes_ask_dollars") or market.get("yes_ask"))
        if yes_ask <= 0 or yes_ask >= 100:
            return None
        yes_bid = self._to_int_cents(market.get("yes_bid_dollars") or market.get("yes_bid"))
        last = self._to_int_cents(market.get("last_price_dollars") or market.get("last_price"))

        ctype = meta.contract_type
        extras = meta.extra

        try:
            if self._model is not None:
                full = self._model.predict_full(meta.raw_id, meta)
            else:
                full = {"probability": 0.5, "confidence": 0.0, "model_type": "uniform_prior"}
        except Exception as exc:
            logger.debug("NFL predict failed for %s: %s", ticker, exc)
            return None

        model_prob = full.get("probability")
        if model_prob is None or model_prob <= 0 or model_prob >= 1:
            return None

        # Reference (sportsbook) — only meaningful when both teams are present.
        ref_prob: float | None = None
        ref_label: str | None = None
        ref_n_books: int | None = None
        ref_books: tuple[str, ...] = ()
        ref_best: float | None = None
        ref_worst: float | None = None
        if extras.get("home_team") and extras.get("away_team"):
            home_full = _KALSHI_TO_ODDS.get(extras.get("home_team", ""), "")
            away_full = _KALSHI_TO_ODDS.get(extras.get("away_team", ""), "")
            game_odds = odds_lookup.get((home_full, away_full)) if home_full and away_full else None
            if game_odds is not None:
                team = extras.get("team", "")
                if team == extras.get("home_team"):
                    ref_prob = game_odds.home_implied_prob
                    ref_best = game_odds.home_best_american
                    ref_worst = game_odds.home_worst_american
                else:
                    ref_prob = game_odds.away_implied_prob
                    ref_best = game_odds.away_best_american
                    ref_worst = game_odds.away_worst_american
                ref_label = "DK · FD · BetMGM · Caesars · Pinnacle (median, de-vigged)"
                ref_n_books = game_odds.n_books
                ref_books = game_odds.books

        edge_market, edge_ref, ev = compute_edges(
            yes_ask_cents=yes_ask,
            model_prob=model_prob,
            reference_prob=ref_prob,
        )

        closes_at = self._parse_expiry(market.get("expiration_time"))
        title = self._title(meta, extras)
        return EventOpportunity(
            domain="nfl",
            contract_id=ticker,
            event_id=str(extras.get("game_key", ticker)),
            event_type=ctype,
            title=title,
            starts_at=None,  # NFL parser doesn't encode game_date
            closes_at=closes_at,
            status="scheduled",
            yes_ask_cents=yes_ask,
            yes_bid_cents=yes_bid,
            yes_last_cents=last,
            volume=market_count_field(market, "volume_fp"),
            open_interest=float(market.get("open_interest_fp") or market.get("open_interest") or 0),
            model_prob=float(model_prob),
            model_confidence=float(full.get("confidence", 0.0) or 0.0),
            model_prob_lower=full.get("prob_lower"),
            model_prob_upper=full.get("prob_upper"),
            model_notes=full.get("model_type"),
            reference_prob=ref_prob,
            reference_label=ref_label,
            reference_n_books=ref_n_books,
            reference_books=ref_books,
            reference_best_american=ref_best,
            reference_worst_american=ref_worst,
            edge_vs_market_cents=edge_market,
            edge_vs_reference_cents=edge_ref,
            ev_per_dollar=ev,
            extras={
                "home_team": extras.get("home_team"),
                "away_team": extras.get("away_team"),
                "team": extras.get("team"),
                "season": extras.get("season"),
                "line": extras.get("line"),
                "direction": extras.get("direction"),
                "conference": extras.get("conference"),
            },
        )

    def _ensure_model(self) -> None:
        if self._model is not None:
            return
        try:
            from sibyl.domains.nfl.model import NFLPredictionModel

            self._model = NFLPredictionModel(model_dir=self._model_dir)
            self._model.load()
        except Exception as exc:
            logger.debug("NFL model load deferred: %s", exc)
            self._model = None

    async def _db_game_window(self) -> tuple[date | None, date | None]:
        # NFL DB lives in nfl-analytics, not in this repo's plugin tables.
        # Status detection falls back to calendar-only (handled upstream).
        return None, None

    async def _fetch_odds(self) -> dict[tuple[str, str], GameOdds]:
        client = self._odds_client or OddsClient.from_env()
        if not client.is_configured:
            return {}
        try:
            games = await client.fetch_h2h(SportKey.NFL)
        except Exception as exc:
            logger.warning("NFL odds fetch failed: %s", exc)
            return {}
        return {(g.home_team, g.away_team): g for g in games}

    @staticmethod
    def _to_int_cents(v: Any) -> int:
        if v is None:
            return 0
        if isinstance(v, int):
            return int(v)
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0
        return int(round(f * 100)) if f <= 1.5 else int(round(f))

    @staticmethod
    def _parse_expiry(expiry: Any) -> datetime | None:
        """Parse a Kalshi ``expiration_time`` string into an aware datetime.

        Returns ``None`` when ``expiry`` is absent, ``None``, or unparseable —
        never raises.
        """
        if expiry is None:
            return None
        try:
            dt = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def _title(meta: Any, extras: dict[str, Any]) -> str:
        ctype = meta.contract_type
        team = extras.get("team", "")
        away = extras.get("away_team", "")
        home = extras.get("home_team", "")
        if ctype == "win" and home and away:
            return f"{away} @ {home} · YES {team}"
        if ctype == "spread":
            line = extras.get("line", 0) or 0
            return f"{away} @ {home} · spread {line:+}"
        if ctype == "total":
            return f"{away} @ {home} · total {extras.get('line', '?')}"
        if ctype == "win_total":
            d = extras.get("direction", "")
            return f"{team} · season wins {d} {extras.get('line', '?')}"
        if ctype == "super_bowl":
            return f"{team} · Super Bowl"
        if ctype in ("afc_championship", "nfc_championship"):
            return f"{team} · {extras.get('conference', '?')} Championship"
        assert isinstance(meta.raw_id, str)
        return meta.raw_id
