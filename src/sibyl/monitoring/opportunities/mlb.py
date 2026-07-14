"""MLB opportunity scanner — Kalshi MLB contracts × mlb_v3 model × sportsbook consensus.

Mirrors :class:`opportunities.nhl.NHLOpportunityScanner` with MLB-specific
swaps: model artifact at ``models/mlb_v3``, KXMLBGAME (per-game moneyline)
+ KXMLB (futures) Kalshi series, Odds API ``baseball_mlb`` reference, and a
30-team Kalshi→Odds-API name map.

Game-level KXMLBGAME contracts (parsed by ``MLBContractParser`` after the
2026-05 update) carry full home/away/game_date in extras and route to the
``win`` model path. KXMLB futures (``world_series`` / ``pennant`` /
``division``) return uniform 0.5 from the model — no trained futures model
exists yet — so the scanner returns them with a clear note rather than a
fake signal.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pandas as pd

from sibyl.domains.mlb.db import MLBDatabase
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser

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
_MLB_SERIES_TICKERS = ("KXMLBGAME", "KXMLB")

# Kalshi MLB team codes → The Odds API full team names. Kalshi uses 2- or
# 3-letter codes (NYY, SF, LAD, AZ, etc.); Odds API uses long names.
_KALSHI_TO_ODDS: dict[str, str] = {
    "ARI": "Arizona Diamondbacks",
    "AZ": "Arizona Diamondbacks",
    "ATL": "Atlanta Braves",
    "BAL": "Baltimore Orioles",
    "BOS": "Boston Red Sox",
    "CHC": "Chicago Cubs",
    "CWS": "Chicago White Sox",
    "CIN": "Cincinnati Reds",
    "CLE": "Cleveland Guardians",
    "COL": "Colorado Rockies",
    "DET": "Detroit Tigers",
    "HOU": "Houston Astros",
    "KC": "Kansas City Royals",
    "KCR": "Kansas City Royals",
    "LAA": "Los Angeles Angels",
    "LAD": "Los Angeles Dodgers",
    "MIA": "Miami Marlins",
    "MIL": "Milwaukee Brewers",
    "MIN": "Minnesota Twins",
    "NYM": "New York Mets",
    "NYY": "New York Yankees",
    "OAK": "Athletics",  # 2025+ relocation per OddsAPI naming
    "ATH": "Athletics",
    "PHI": "Philadelphia Phillies",
    "PIT": "Pittsburgh Pirates",
    "SD": "San Diego Padres",
    "SDP": "San Diego Padres",
    "SF": "San Francisco Giants",
    "SFG": "San Francisco Giants",
    "SEA": "Seattle Mariners",
    "STL": "St. Louis Cardinals",
    "TB": "Tampa Bay Rays",
    "TBR": "Tampa Bay Rays",
    "TEX": "Texas Rangers",
    "TOR": "Toronto Blue Jays",
    "WSH": "Washington Nationals",
    "WAS": "Washington Nationals",
}


class MLBOpportunityScanner:
    """MLB Kalshi opportunity scanner."""

    domain = "mlb"

    def __init__(
        self,
        *,
        model_dir: str = "models/mlb_v3",
        mlb_db: MLBDatabase | None = None,
        odds_client: OddsClient | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._mlb_db = mlb_db
        self._odds_client = odds_client
        self._model: MLBPredictionModel | None = None
        self._parser = MLBContractParser()

    # ────────────────────────────────────────────────────────────────
    # PUBLIC API
    # ────────────────────────────────────────────────────────────────
    async def status(self, today: date | None = None) -> DomainStatus:
        today = today or _et_today()
        last, nxt = await self._db_game_window()
        season = detect_season_status(
            "mlb",
            today,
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
            if op_status == OpportunityStatus.OFFSEASON
            else None,
        )

    async def scan(self) -> list[EventOpportunity]:
        try:
            raw_markets = await self._fetch_open_kalshi_markets()
        except Exception as exc:
            logger.warning("MLB Kalshi public REST failed: %s", exc)
            return []
        if not raw_markets:
            return []

        try:
            self._ensure_model()
        except Exception as exc:
            logger.warning("MLB model load failed: %s", exc)
            # Continue with futures-only — model load failure shouldn't kill
            # the whole domain since futures use a uniform 0.5 anyway.
            self._model = None
        supporting = self._load_supporting()
        odds_lookup = await self._fetch_odds()

        out: list[EventOpportunity] = []
        for raw in raw_markets:
            opp = self._score_one(raw, supporting, odds_lookup)
            if opp is not None:
                out.append(opp)
        return out

    # ────────────────────────────────────────────────────────────────
    # KALSHI MARKET FETCH
    # ────────────────────────────────────────────────────────────────
    async def _fetch_open_kalshi_markets(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(
            headers={"User-Agent": "Sibyl-Sports/1.0"},
            timeout=httpx.Timeout(20.0),
        ) as client:
            for series in _MLB_SERIES_TICKERS:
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

    # ────────────────────────────────────────────────────────────────
    # SCORING
    # ────────────────────────────────────────────────────────────────
    def _score_one(
        self,
        market: dict[str, Any],
        supporting: dict[str, pd.DataFrame],
        odds_lookup: dict[tuple[str, str], GameOdds],
    ) -> EventOpportunity | None:
        ticker = str(market.get("ticker", ""))
        meta = self._parser.parse(ticker) if self._parser.can_handle(ticker) else None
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
            if ctype == "win" and self._model is not None:
                full = self._predict_game(meta, supporting)
            elif ctype in ("world_series", "pennant", "division"):
                # MLB has no trained futures model. predict_full returns
                # uniform 0.5 — surface as an "uninformed" signal rather
                # than fake confidence.
                full = {"probability": 0.5, "confidence": 0.0, "model_type": "uniform_prior"}
            else:
                return None
        except Exception as exc:
            logger.debug("MLB predict failed for %s: %s", ticker, exc)
            return None

        model_prob = full.get("probability")
        # MLB futures (world_series/pennant/division) have no trained model, so
        # the branch above hardcodes a uniform 0.5 placeholder. Letting that 0.5
        # flow into compute_edges produced absurd dashboard numbers — a 1-2¢ ask
        # vs a 50% "model" rendered +2400-4900% EV and a fake +48¢ K↔M edge.
        # Emit the row for visibility but drop the probability to None so the
        # derived edge/EV metrics stay None and the Sports page renders Mdl /
        # edges / EV as em-dash. See docs/dashboard_audit_2026-06-09.md finding #6.
        if full.get("model_type") == "uniform_prior":
            model_prob = None
        elif model_prob is None or model_prob <= 0 or model_prob >= 1:
            return None

        # Reference (sportsbook) — only for game-level moneylines with
        # both teams present.
        ref_prob: float | None = None
        ref_label: str | None = None
        ref_n_books: int | None = None
        ref_books: tuple[str, ...] = ()
        ref_best: float | None = None
        ref_worst: float | None = None
        if ctype == "win" and extras.get("home_team") and extras.get("away_team"):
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

        starts_at = self._parse_starts_at(extras.get("game_date"), extras.get("game_start_utc"))
        closes_at = self._parse_expiry(market.get("expiration_time"))
        title = self._title(meta, extras)
        op_status = self._opp_status(extras, starts_at)
        return EventOpportunity(
            domain="mlb",
            contract_id=ticker,
            event_id=str(extras.get("game_key", ticker)),
            event_type=ctype,
            title=title,
            starts_at=starts_at,
            closes_at=closes_at,
            status=op_status,
            yes_ask_cents=yes_ask,
            yes_bid_cents=yes_bid,
            yes_last_cents=last,
            volume=int(market.get("volume", 0) or 0),
            open_interest=float(market.get("open_interest_fp") or market.get("open_interest") or 0),
            model_prob=float(model_prob) if model_prob is not None else None,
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
                "is_home": extras.get("is_home"),
                "season": extras.get("season"),
                "league": extras.get("league"),
                "division": extras.get("division"),
                "line": extras.get("line"),
                "direction": extras.get("direction"),
            },
        )

    def _predict_game(self, meta: Any, supporting: dict[str, pd.DataFrame]) -> dict[str, Any]:
        extras = meta.extra
        game_date = extras.get("game_date")
        games_df = supporting["games_df"]
        if game_date is not None and not games_df.empty:
            try:
                gd = pd.to_datetime(game_date).date()
                sliced = games_df[games_df["game_date"] < gd]
            except Exception:
                sliced = games_df
        else:
            sliced = games_df
        ctx: dict[str, Any] = {
            "home_team": extras["home_team"],
            "away_team": extras["away_team"],
            "game_date": game_date,
            "games_df": sliced,
            "pitching_df": supporting.get("pitching_df"),
            "batting_df": supporting.get("batting_df"),
            "statcast_df": supporting.get("statcast_df"),
            "rosters_df": supporting.get("rosters_df"),
            "standings_df": supporting.get("standings_df"),
        }
        assert self._model is not None
        return self._model.predict_full(meta.raw_id, meta, **ctx)

    # ────────────────────────────────────────────────────────────────
    # SUPPORTING DATA
    # ────────────────────────────────────────────────────────────────
    def _ensure_model(self) -> None:
        if self._model is not None and getattr(self._model, "_loaded", False):
            return
        if self._mlb_db is None:
            self._mlb_db = MLBDatabase()
        self._model = MLBPredictionModel(model_dir=self._model_dir, db=self._mlb_db)
        self._model.load()

    def _load_supporting(self) -> dict[str, pd.DataFrame]:
        if self._mlb_db is None:
            try:
                self._mlb_db = MLBDatabase()
            except Exception as exc:
                logger.debug("MLBDatabase init failed: %s", exc)
                return {"games_df": pd.DataFrame()}

        seasons = self._current_seasons()
        history_min = min(seasons) - 1
        out: dict[str, pd.DataFrame] = {}
        # Schema discovered from refit_nhl_beta_cal.py-style + mlb/db.py docs.
        # Soft-fail per query: a missing supporting table doesn't kill the scan.
        queries: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
            (
                "games_df",
                "SELECT game_id, season, game_date, home_team, away_team, "
                "home_score, away_score, home_starter_id, away_starter_id "
                "FROM mlb_games WHERE season >= %s AND home_score IS NOT NULL "
                "AND away_score IS NOT NULL",
                (history_min,),
            ),
            ("pitching_df", "SELECT * FROM mlb_pitching_stats WHERE season = ANY(%s)", (seasons,)),
            ("batting_df", "SELECT * FROM mlb_batting_stats WHERE season = ANY(%s)", (seasons,)),
            ("rosters_df", "SELECT * FROM mlb_rosters WHERE season = ANY(%s)", (seasons,)),
            ("standings_df", "SELECT * FROM mlb_standings WHERE season = ANY(%s)", (seasons,)),
        )
        for key, sql, params in queries:
            try:
                df = self._mlb_db.fetch_dataframe(sql, params)
                out[key] = df if df is not None else pd.DataFrame()
            except Exception as exc:
                logger.debug("MLB %s query failed: %s", key, exc)
                out[key] = pd.DataFrame()
        if not out["games_df"].empty:
            try:
                out["games_df"]["game_date"] = pd.to_datetime(out["games_df"]["game_date"]).dt.date
            except Exception:
                pass
        return out

    async def _db_game_window(self) -> tuple[date | None, date | None]:
        if self._mlb_db is None:
            try:
                self._mlb_db = MLBDatabase()
            except Exception:
                return None, None
        last: date | None = None
        nxt: date | None = None
        try:
            df = self._mlb_db.fetch_dataframe(
                "SELECT MAX(game_date) AS d FROM mlb_games "
                "WHERE home_score IS NOT NULL AND away_score IS NOT NULL",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                last = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        try:
            df = self._mlb_db.fetch_dataframe(
                "SELECT MIN(game_date) AS d FROM mlb_games WHERE game_date >= CURRENT_DATE",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                nxt = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        return last, nxt

    async def _fetch_odds(self) -> dict[tuple[str, str], GameOdds]:
        client = self._odds_client or OddsClient.from_env()
        if not client.is_configured:
            return {}
        try:
            games = await client.fetch_h2h(SportKey.MLB)
        except Exception as exc:
            logger.warning("MLB odds fetch failed: %s", exc)
            return {}
        return {(g.home_team, g.away_team): g for g in games}

    # ────────────────────────────────────────────────────────────────
    # SMALL HELPERS
    # ────────────────────────────────────────────────────────────────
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
    def _current_seasons() -> list[int]:
        # MLB regular season: late-March through early-October. Calendar
        # year is the season year (unlike NHL which spans two years).
        today = _et_today()
        # Use current-year + previous-year so April-October data is fresh,
        # offseason periods still pull last full season.
        return [today.year, today.year - 1]

    @staticmethod
    def _parse_starts_at(game_date: Any, game_start_utc: str | None) -> datetime | None:
        # Prefer the full tz-aware UTC start the parser resolves for KXMLBGAME
        # (correct ET→UTC incl. the date rollover of a late game). Fall back to the
        # bare game_date (midnight UTC) for MLB tickers that carry no time.
        if game_start_utc:
            try:
                dt = datetime.fromisoformat(game_start_utc)
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                # The parser only ever emits a valid ISO string or None, so this is
                # pure defense — but log it so a future schema drift is traceable
                # instead of silently degrading to the game_date fallback.
                logger.debug("unparseable game_start_utc %r; falling back", game_start_utc)
        if game_date is None:
            return None
        try:
            ts = pd.to_datetime(game_date)
            if ts is None or pd.isna(ts):
                return None
            dt = ts.to_pydatetime()
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            assert isinstance(dt, datetime)
            return dt
        except Exception:
            return None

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
        if ctype == "world_series":
            return f"{team} · World Series"
        if ctype == "pennant":
            return f"{team} · {extras.get('league', '?')} Pennant"
        if ctype == "division":
            return f"{team} · {extras.get('division', '?')} Division"
        assert isinstance(meta.raw_id, str)
        return meta.raw_id

    @staticmethod
    def _opp_status(extras: dict[str, Any], starts_at: datetime | None) -> str:
        if starts_at is None:
            return "scheduled"
        now = datetime.now(UTC)
        delta = (now - starts_at).total_seconds()
        if delta < 0:
            return "scheduled"
        if delta < 4 * 3600:  # MLB games avg 3h
            return "in_progress"
        return "completed"
