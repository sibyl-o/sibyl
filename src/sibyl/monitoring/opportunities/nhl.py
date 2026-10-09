"""NHL opportunity scanner — Kalshi NHL contracts × nhl_v1 model × sportsbook consensus.

Discovers active KXNHLGAME (game-level moneylines) and KXNHL (Cup/conf/div
futures) markets, scores each with the production model, joins game-level
contracts to sportsbook consensus from the Odds API, and returns one
:class:`EventOpportunity` per contract.

Implements :class:`OpportunityScanner`.

Key details:
- Game-level model needs a games_df slice strictly before each game's
  date for point-in-time feature extraction. The supporting frames
  (goalie/skater/rosters/standings) are loaded once per scan and reused.
- Futures (Cup/conf/div) reuse the auto-built bracket from the model; no
  per-contract feature extraction needed.
- Reference (sportsbook) probability matches a Kalshi game to an Odds API
  event by team-name normalization.
- Binary-pair dedupe per ``.claude/rules/kalshi-betting.md`` is NOT applied
  here — both YES sides are returned so the dashboard can show all
  opportunities. Operators can apply the dedupe rule in the UI by
  ranking-and-picking-best, which is what the scoring logic does
  automatically: opposite sides have inverted edges so only one will
  appear positive.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pandas as pd

from sibyl.domains.nhl.db import NHLDatabase
from sibyl.domains.nhl.market_scanner import NHLScanResult
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser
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

# Kalshi public market endpoint — auth not required for read-only listings.
# Order placement requires RSA-PSS auth via KalshiClient, but we don't route
# orders here. This avoids forcing the dashboard process to have Kalshi
# credentials.
_KALSHI_PUBLIC_BASE = "https://api.elections.kalshi.com/trade-api/v2"
_NHL_SERIES_TICKERS = ("KXNHLGAME", "KXNHL")

# Map Kalshi 2/3-letter team codes to The Odds API full team names.
# Maintained explicitly because the Odds API uses long names but Kalshi
# uses short codes — we can't fuzzy-match safely.
_KALSHI_TO_ODDS: dict[str, str] = {
    "ANA": "Anaheim Ducks",
    "ARI": "Arizona Coyotes",
    "BOS": "Boston Bruins",
    "BUF": "Buffalo Sabres",
    "CGY": "Calgary Flames",
    "CAR": "Carolina Hurricanes",
    "CHI": "Chicago Blackhawks",
    "COL": "Colorado Avalanche",
    "CBJ": "Columbus Blue Jackets",
    "DAL": "Dallas Stars",
    "DET": "Detroit Red Wings",
    "EDM": "Edmonton Oilers",
    "FLA": "Florida Panthers",
    "LA": "Los Angeles Kings",
    "MIN": "Minnesota Wild",
    "MTL": "Montréal Canadiens",
    "NSH": "Nashville Predators",
    "NJ": "New Jersey Devils",
    "NYI": "New York Islanders",
    "NYR": "New York Rangers",
    "OTT": "Ottawa Senators",
    "PHI": "Philadelphia Flyers",
    "PIT": "Pittsburgh Penguins",
    "SJ": "San Jose Sharks",
    "SEA": "Seattle Kraken",
    "STL": "St. Louis Blues",
    "TB": "Tampa Bay Lightning",
    "TOR": "Toronto Maple Leafs",
    "UTA": "Utah Hockey Club",
    "VAN": "Vancouver Canucks",
    "VGK": "Vegas Golden Knights",
    "WSH": "Washington Capitals",
    "WPG": "Winnipeg Jets",
}


class NHLOpportunityScanner:
    """NHL Kalshi opportunity scanner.

    Lazy-loads the NHL model on first ``scan()`` call. Caches supporting
    DataFrames per scan so multiple game predictions reuse the same
    in-memory snapshot.
    """

    domain = "nhl"

    def __init__(
        self,
        *,
        model_dir: str = "models/nhl_v1",
        nhl_db: NHLDatabase | None = None,
        odds_client: OddsClient | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._nhl_db = nhl_db
        self._odds_client = odds_client
        self._model: NHLPredictionModel | None = None
        self._parser = NHLContractParser()
        # Scanner-owned standings season cache.  Populated by _ensure_model()
        # via a direct MAX(season) query so the futures season-mismatch guard
        # is deterministic regardless of whether the model has built its
        # bracket yet (cold-model case: _futures_standings_season is None
        # until the first futures prediction runs the lazy bracket build).
        # None = DB unavailable or no rows → fall through, do NOT suppress.
        self._standings_season_cache: int | None = None

    # ────────────────────────────────────────────────────────────────
    # PUBLIC API
    # ────────────────────────────────────────────────────────────────
    async def status(self, today: date | None = None) -> DomainStatus:
        today = today or _et_today()
        last, nxt, last_game_type, last_game_state = await self._db_game_window()
        season = detect_season_status(
            "nhl",
            today,
            last_completed_game=last,
            next_scheduled_game=nxt,
            last_game_type=last_game_type,
            last_game_state=last_game_state,
        )
        op_status = season_to_opportunity_status(season)
        if op_status == OpportunityStatus.UNKNOWN:
            op_status = OpportunityStatus.DORMANT
        return DomainStatus(
            domain="nhl",
            status=op_status,
            season_label=season_label("nhl", season),
            next_milestone=next_milestone("nhl", today)
            if op_status == OpportunityStatus.OFFSEASON
            else None,
        )

    async def scan(self) -> list[EventOpportunity]:
        # 1. Discover active Kalshi NHL markets via public REST (no auth).
        try:
            raw_markets = await self._fetch_open_kalshi_markets()
        except Exception as exc:
            logger.warning("NHL Kalshi public REST failed: %s", exc)
            return []
        if not raw_markets:
            return []

        # 2. Load model + supporting frames.
        try:
            self._ensure_model()
        except Exception as exc:
            logger.warning("NHL model load failed: %s", exc)
            return []
        supporting = self._load_supporting()

        # 3. Pull sportsbook consensus once for the whole scan.
        odds_lookup = await self._fetch_odds()

        # 4. Score each parsed market.
        out: list[EventOpportunity] = []
        for res in raw_markets:
            opp = self._score_one(res, supporting, odds_lookup)
            if opp is not None:
                out.append(opp)
        return out

    async def _fetch_open_kalshi_markets(self) -> list[NHLScanResult]:
        """Page through KXNHLGAME + KXNHL via the public REST endpoint.

        Returns NHLScanResult objects (the existing dataclass — same shape
        as ``NHLMarketScanner`` would produce) so downstream code is
        agnostic to the source.
        """
        out: list[NHLScanResult] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(
            headers={"User-Agent": "Sibyl-Sports/1.0"},
            timeout=httpx.Timeout(20.0),
        ) as client:
            for series in _NHL_SERIES_TICKERS:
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
                        # yes_ask comes back as decimal-dollar string in the
                        # public endpoint; normalize to int cents [0, 100].
                        yes_ask = self._to_int_cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
                        yes_bid = self._to_int_cents(m.get("yes_bid_dollars") or m.get("yes_bid"))
                        last = self._to_int_cents(
                            m.get("last_price_dollars") or m.get("last_price")
                        )
                        parsed = (
                            self._parser.parse(ticker) if self._parser.can_handle(ticker) else None
                        )
                        out.append(
                            NHLScanResult(
                                ticker=ticker,
                                event_ticker=str(m.get("event_ticker", "")),
                                title=str(m.get("title") or m.get("yes_sub_title") or ""),
                                status=str(m.get("status", "")),
                                market_type=str(m.get("market_type", "")),
                                yes_bid=yes_bid,
                                yes_ask=yes_ask,
                                last_price=last,
                                volume=market_count_field(m, "volume_fp"),
                                open_interest=market_count_field(m, "open_interest_fp"),
                                expiry=m.get("expiration_time"),
                                market_group="game" if series == "KXNHLGAME" else "futures",
                                parsed=parsed,
                            )
                        )
                    cursor = j.get("cursor") or None
                    if not cursor:
                        break
        return out

    @staticmethod
    def _to_int_cents(v: Any) -> int:
        """Kalshi public endpoint mixes string-dollar and int-cent forms."""
        if v is None:
            return 0
        if isinstance(v, int):
            return int(v)
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0
        # Heuristic: ≤1.5 = decimal dollars, >1.5 = already cents.
        return int(round(f * 100)) if f <= 1.5 else int(round(f))

    # ────────────────────────────────────────────────────────────────
    # SCORING
    # ────────────────────────────────────────────────────────────────
    def _score_one(
        self,
        res: NHLScanResult,
        supporting: dict[str, pd.DataFrame],
        odds_lookup: dict[tuple[str, str], GameOdds],
    ) -> EventOpportunity | None:
        meta = res.parsed
        if meta is None:
            return None
        if res.yes_ask is None or res.yes_ask <= 0 or res.yes_ask >= 100:
            return None

        ctype = meta.contract_type
        extras: dict[str, Any] = dict(meta.extra)

        try:
            if ctype == "moneyline":
                full = self._predict_moneyline(meta, supporting)
            elif ctype in ("stanley_cup", "conference", "division"):
                # Season-mismatch guard (SF-2/SF-3): the futures bracket is
                # seeded from MAX(season) in nhl_standings.  When the contract
                # references a later season (e.g. KXNHL-27-* vs 2026 standings)
                # the model has no valid bracket and would emit confident edges
                # on a field that doesn't exist yet.  Suppress the row entirely
                # so the pane stays clean.
                #
                # Use the scanner-owned _standings_season_cache (populated once
                # in _ensure_model via a direct MAX(season) query) instead of
                # the model's _futures_standings_season attribute which is only
                # set as a side-effect of the lazy bracket build.  On a cold
                # model the attribute is None until the FIRST futures prediction
                # runs, meaning the first KXNHL-27-* row in a scan leaked
                # through unguarded (ghost row per cold scan).
                contract_season: int | None = extras.get("season")
                standings_season: int | None = self._standings_season_cache
                if (
                    contract_season is not None
                    and standings_season is not None
                    and contract_season > standings_season
                ):
                    logger.debug(
                        "NHL futures suppressed — contract season %d > standings season %d "
                        "(no bracket available yet): %s",
                        contract_season,
                        standings_season,
                        res.ticker,
                    )
                    return None
                full = self._predict_futures(meta)
            else:
                return None  # puck_line/total: deferred
        except Exception as exc:
            logger.debug("NHL predict failed for %s: %s", res.ticker, exc)
            return None

        model_prob = full.get("probability")
        if full.get("should_trade") is False:
            # The model declined the contract (#2519: NHL futures are gated off,
            # ADR-031). Keep the market row but drop its model number, as MLB does
            # for its uniform_prior futures. Its 0.5 placeholder would otherwise
            # reach compute_edges and show a fake edge (+40c on a 10c ask).
            model_prob = None
        elif model_prob is None or model_prob <= 0 or model_prob >= 1:
            return None

        # Reference (sportsbook) — only for game-level moneylines
        ref_prob: float | None = None
        ref_label: str | None = None
        ref_n_books: int | None = None
        ref_books: tuple[str, ...] = ()
        ref_best: float | None = None
        ref_worst: float | None = None
        if ctype == "moneyline":
            home_full = _KALSHI_TO_ODDS.get(extras.get("home_team", ""), "")
            away_full = _KALSHI_TO_ODDS.get(extras.get("away_team", ""), "")
            game_odds = odds_lookup.get((home_full, away_full)) if home_full and away_full else None
            if game_odds is not None:
                team = extras.get("team", "")
                # Which side is YES on?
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

        # For futures, annotate the prediction dict with standings staleness so
        # _model_notes can surface it to the dashboard without a separate query.
        if ctype in ("stanley_cup", "conference", "division") and self._model is not None:
            age = self._model._futures_standings_age_days  # noqa: SLF001
            if age >= 0:
                full = dict(full)  # shallow copy — don't mutate the model's cache
                full["standings_age_days"] = age

        edge_market, edge_ref, ev = compute_edges(
            yes_ask_cents=res.yes_ask,
            model_prob=model_prob,
            reference_prob=ref_prob,
        )

        starts_at = self._parse_starts_at(extras.get("game_date"))
        closes_at = self._parse_expiry(res.expiry)

        title = self._title(meta, extras)
        op_status = self._opp_status(extras, starts_at)
        return EventOpportunity(
            domain="nhl",
            contract_id=res.ticker,
            event_id=str(extras.get("game_key", res.ticker)),
            event_type=ctype,
            title=title,
            starts_at=starts_at,
            closes_at=closes_at,
            status=op_status,
            yes_ask_cents=int(res.yes_ask or 0),
            yes_bid_cents=int(res.yes_bid or 0),
            yes_last_cents=int(res.last_price or 0),
            volume=int(res.volume or 0),
            open_interest=float(res.open_interest or 0),
            model_prob=float(model_prob) if model_prob is not None else None,
            model_confidence=float(full.get("confidence", 0.0) or 0.0),
            model_prob_lower=full.get("prob_lower"),
            model_prob_upper=full.get("prob_upper"),
            model_notes=self._model_notes(full, ctype),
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
                "line": extras.get("line"),
                "direction": extras.get("direction"),
                "conference": extras.get("conference"),
                "division": extras.get("division"),
            },
        )

    def _predict_moneyline(self, meta: Any, supporting: dict[str, pd.DataFrame]) -> dict[str, Any]:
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
        ctx = {
            "home_team": extras["home_team"],
            "away_team": extras["away_team"],
            "game_date": game_date,
            "game_type": "P" if self._is_playoff_window() else "R",
            "games_df": sliced,
            "goalie_df": supporting["goalie_df"],
            "skater_df": supporting["skater_df"],
            "rosters_df": supporting["rosters_df"],
            "standings_df": supporting["standings_df"],
        }
        assert self._model is not None
        return self._model.predict_full(meta.raw_id, meta, **ctx)

    def _predict_futures(self, meta: Any) -> dict[str, Any]:
        assert self._model is not None
        return self._model.predict_full(meta.raw_id, meta)

    # ────────────────────────────────────────────────────────────────
    # SUPPORTING DATA
    # ────────────────────────────────────────────────────────────────
    def _ensure_model(self) -> None:
        if self._model is not None and self._model._loaded:  # noqa: SLF001 — load flag
            return
        if self._nhl_db is None:
            self._nhl_db = NHLDatabase()
        self._model = NHLPredictionModel(model_dir=self._model_dir, db=self._nhl_db)
        self._model.load()
        # Query the standings season directly so the futures season-mismatch
        # guard is deterministic — no dependency on the model's lazy bracket
        # build which only sets _futures_standings_season as a side effect of
        # the first futures prediction call (cold-model gap).
        try:
            df = self._nhl_db.fetch_dataframe(
                "SELECT MAX(season) AS season FROM nhl_standings",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["season"] is not None:
                self._standings_season_cache = int(df.iloc[0]["season"])
        except Exception as exc:
            logger.debug("NHL standings MAX(season) query failed: %s", exc)
            # Fall through: _standings_season_cache stays None → guard disarmed.

    def _load_supporting(self) -> dict[str, pd.DataFrame]:
        if self._nhl_db is None:
            self._nhl_db = NHLDatabase()
        seasons = self._current_seasons()
        history_min = min(seasons) - 1
        out: dict[str, pd.DataFrame] = {}
        queries: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
            (
                "games_df",
                "SELECT game_id, season, game_date, home_team, away_team, "
                "home_score, away_score, home_shots, away_shots, "
                "home_starter_id, away_starter_id, "
                "game_type, game_state, venue FROM nhl_games "
                "WHERE season >= %s AND home_score IS NOT NULL "
                "AND away_score IS NOT NULL",
                (history_min,),
            ),
            ("goalie_df", "SELECT * FROM nhl_goalie_stats WHERE season = ANY(%s)", (seasons,)),
            ("skater_df", "SELECT * FROM nhl_skater_stats WHERE season = ANY(%s)", (seasons,)),
            ("rosters_df", "SELECT * FROM nhl_rosters WHERE season = ANY(%s)", (seasons,)),
            ("standings_df", "SELECT * FROM nhl_standings WHERE season = ANY(%s)", (seasons,)),
        )
        for key, sql, params in queries:
            try:
                df = self._nhl_db.fetch_dataframe(sql, params)
                out[key] = df if df is not None else pd.DataFrame()
            except Exception as exc:
                logger.warning("NHL %s query failed: %s", key, exc)
                out[key] = pd.DataFrame()
        if "games_df" in out and not out["games_df"].empty:
            try:
                out["games_df"]["game_date"] = pd.to_datetime(out["games_df"]["game_date"]).dt.date
            except Exception:
                pass
        return out

    async def _db_game_window(self) -> tuple[date | None, date | None, str | None, str | None]:
        """Most-recent completed game date, next scheduled date, last game_type and game_state.

        Returns a 4-tuple: (last_date, next_date, last_game_type, last_game_state).
        ``last_game_type`` is the ``game_type`` column value from the most-recent
        completed row (``'P'`` = playoff, ``'R'`` = regular season), or ``None``
        if the DB is unavailable or the column is absent.
        ``last_game_state`` is the ``game_state`` column value from the same row
        (e.g. ``'OFF'`` = official/final), or ``None`` if unavailable.
        """
        if self._nhl_db is None:
            try:
                self._nhl_db = NHLDatabase()
            except Exception:
                return None, None, None, None
        last: date | None = None
        last_game_type: str | None = None
        last_game_state: str | None = None
        nxt: date | None = None
        try:
            df = self._nhl_db.fetch_dataframe(
                "SELECT game_date, game_type, game_state FROM nhl_games "
                "WHERE home_score IS NOT NULL AND away_score IS NOT NULL "
                "ORDER BY game_date DESC LIMIT 1",
                (),
            )
            if df is not None and not df.empty:
                row = df.iloc[0]
                if row["game_date"] is not None:
                    last = pd.to_datetime(row["game_date"]).date()
                if "game_type" in df.columns and row["game_type"] is not None:
                    last_game_type = str(row["game_type"]).upper()
                if "game_state" in df.columns and row["game_state"] is not None:
                    last_game_state = str(row["game_state"]).upper()
        except Exception:
            pass
        try:
            df = self._nhl_db.fetch_dataframe(
                "SELECT MIN(game_date) AS d FROM nhl_games "
                "WHERE game_date >= CURRENT_DATE AND game_state IN "
                "('FUT', 'PRE', 'OFF', 'LIVE', 'CRIT', 'PPD')",
                (),
            )
            if df is not None and not df.empty and df.iloc[0]["d"] is not None:
                nxt = pd.to_datetime(df.iloc[0]["d"]).date()
        except Exception:
            pass
        return last, nxt, last_game_type, last_game_state

    async def _fetch_odds(self) -> dict[tuple[str, str], GameOdds]:
        client = self._odds_client or OddsClient.from_env()
        if not client.is_configured:
            return {}
        try:
            games = await client.fetch_h2h(SportKey.NHL)
        except Exception as exc:
            logger.warning("NHL odds fetch failed: %s", exc)
            return {}
        return {(g.home_team, g.away_team): g for g in games}

    # ────────────────────────────────────────────────────────────────
    # SMALL HELPERS
    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _current_seasons() -> list[int]:
        today = _et_today()
        # NHL season: October–April. October-December → season-end-year = year+1.
        if today.month >= 7:
            end_year = today.year + 1
        else:
            end_year = today.year
        return [end_year, end_year - 1]

    @staticmethod
    def _is_playoff_window() -> bool:
        today = _et_today()
        if today.month in (5, 6):
            return True
        if today.month == 4 and today.day >= 15:
            return True
        return False

    @staticmethod
    def _parse_starts_at(game_date: Any) -> datetime | None:
        if game_date is None:
            return None
        try:
            ts = pd.to_datetime(game_date)
            if ts is None or pd.isna(ts):
                return None
            # game_date is a date string; assume UTC midnight (we don't have
            # per-game start times in the contract metadata).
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
        never raises.  The value is wired into ``closes_at`` on the opportunity
        for the detail-panel "Closes at" field; it is NOT used as a headline
        horizon (that is ST6's job).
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
        if ctype == "moneyline":
            return f"{away} @ {home} · YES {team}"
        if ctype == "puck_line":
            line = extras.get("line", 0)
            return f"{away} @ {home} · PL {team} {line:+}"
        if ctype == "total":
            d = extras.get("direction", "")
            line = extras.get("line", 0)
            return f"{away} @ {home} · TOT {d.upper()} {line}"
        if ctype == "stanley_cup":
            return f"{team} · Stanley Cup"
        if ctype == "conference":
            return f"{team} · {extras.get('conference', '?')} Conference"
        if ctype == "division":
            return f"{team} · {extras.get('division', '?')} Division"
        assert isinstance(meta.raw_id, str)
        return meta.raw_id

    @staticmethod
    def _opp_status(extras: dict[str, Any], starts_at: datetime | None) -> str:
        # We don't have authoritative live status from the Kalshi market
        # listing, so derive: if starts_at is in the past more than 4h, treat
        # as in-progress or completed; if in the past more than 6h, completed.
        # A future enhancement would query nhl_games.game_state for the
        # exact game_id, but that's a database join we can skip in v1.
        if starts_at is None:
            return "scheduled"
        now = datetime.now(UTC)
        delta = (now - starts_at).total_seconds()
        if delta < 0:
            return "scheduled"
        if delta < 4 * 3600:
            return "in_progress"
        return "completed"

    @staticmethod
    def _model_notes(full: dict[str, Any], ctype: str) -> str:
        bits: list[str] = []
        if full.get("gated_reason"):
            bits.append(str(full["gated_reason"]))
        if "bayesian_prob" in full:
            bits.append(f"Bayesian blend (60/40): bayes={full['bayesian_prob']:.3f}")
        if ctype in ("stanley_cup", "conference", "division"):
            n = full.get("n_sims")
            if n:
                bits.append(f"{n:,} bracket sims")
            age = full.get("standings_age_days")
            if age is not None and age >= 0:
                bits.append(f"standings {age}d stale")
        return "; ".join(bits) if bits else ""
