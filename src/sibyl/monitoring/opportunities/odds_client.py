"""Read-only Odds API client for sportsbook moneyline consensus.

Helper for sports scanners (NHL/MLB/NFL). NOT used by weather/economics
scanners — they have their own reference sources (GFS ensemble, fed-funds
futures). This client lives in the opportunities package because it's
a cross-sport helper, but it's deliberately scoped to the H2H moneyline
market only — spread/total markets are out of scope here (sports scanners
that price puck-line/total contracts have their own reference logic).

API: https://the-odds-api.com/liveapi/guides/v4/

De-vigging: each bookmaker's quote is converted to raw implied probability,
then home/away renormalized to sum to 1.0 (multiplicative vig removal).
The consensus is the *median* across active books — robust to a stale
or outlier book in a way the mean isn't.
"""

from __future__ import annotations

import asyncio
import logging
import os
import statistics
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

import httpx

from .odds_budget import OddsBudget, odds_request_cost

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
DEFAULT_BOOKMAKERS = ("draftkings", "fanduel", "betmgm", "caesars", "pinnacle")
TIMEOUT_S = 20.0


class SportKey(StrEnum):
    """Odds API sport keys for the three sports we cover."""

    NHL = "icehockey_nhl"
    MLB = "baseball_mlb"
    NFL = "americanfootball_nfl"


@dataclass(frozen=True)
class GameOdds:
    """De-vigged consensus moneyline for one upcoming game."""

    event_id: str
    sport_key: str
    commence_time: datetime
    home_team: str
    away_team: str
    home_implied_prob: float  # de-vigged median across books, [0, 1]
    away_implied_prob: float  # = 1 - home_implied_prob (after de-vig)
    n_books: int
    books: tuple[str, ...]
    # Most generous (largest positive / smallest abs negative) home price.
    home_best_american: float | None
    home_worst_american: float | None
    away_best_american: float | None
    away_worst_american: float | None


def american_to_prob(odds: int | float) -> float | None:
    """American odds → raw implied probability (still includes vig)."""
    try:
        o = float(odds)
    except (TypeError, ValueError):
        return None
    if o > 0:
        return 100.0 / (o + 100.0)
    if o < 0:
        return -o / (-o + 100.0)
    return None


def _header_int(resp: httpx.Response, name: str) -> int | None:
    """Parse an integer Odds API quota header (``x-requests-*``), or None."""
    raw = resp.headers.get(name)
    if raw is None:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _devig(p_home_raw: float, p_away_raw: float) -> tuple[float, float]:
    s = p_home_raw + p_away_raw
    if s <= 0:
        return 0.5, 0.5
    return p_home_raw / s, p_away_raw / s


def _best_worst_american(prices: list[float]) -> tuple[float | None, float | None]:
    """Return (best_for_bettor, worst_for_bettor) American prices.

    "Best for bettor" maximizes payout: most positive value if any positive,
    else closest to zero (smallest absolute value of negative).
    """
    if not prices:
        return None, None
    # Best: highest payout. American odds: +200 > +100 > -100 > -200.
    # That's just numerically descending.
    s = sorted(prices, reverse=True)
    return s[0], s[-1]


def _parse_event(
    event: dict[str, Any],
    sport_key: str,
    bookmaker_filter: set[str] | None,
) -> GameOdds | None:
    try:
        event_id = str(event["id"])
        home = str(event["home_team"])
        away = str(event["away_team"])
        commence = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
    except (KeyError, ValueError, TypeError):
        return None

    home_probs: list[float] = []
    away_probs: list[float] = []
    home_amer: list[float] = []
    away_amer: list[float] = []
    books_used: list[str] = []
    for book in event.get("bookmakers", []):
        key = str(book.get("key", "")).lower()
        if bookmaker_filter is not None and key not in bookmaker_filter:
            continue
        h2h = next((m for m in book.get("markets", []) if m.get("key") == "h2h"), None)
        if not h2h:
            continue
        outcomes = {str(o.get("name", "")): o for o in h2h.get("outcomes", [])}
        if home not in outcomes or away not in outcomes:
            continue
        try:
            ph_raw = outcomes[home].get("price")
            pa_raw = outcomes[away].get("price")
            ph = american_to_prob(ph_raw)
            pa = american_to_prob(pa_raw)
            ph_a = float(ph_raw)
            pa_a = float(pa_raw)
        except (TypeError, ValueError):
            continue
        if ph is None or pa is None:
            continue
        ph_dv, pa_dv = _devig(ph, pa)
        home_probs.append(ph_dv)
        away_probs.append(pa_dv)
        home_amer.append(ph_a)
        away_amer.append(pa_a)
        books_used.append(key)

    if not home_probs:
        return None
    home_med = statistics.median(home_probs)
    away_med = 1.0 - home_med
    h_best, h_worst = _best_worst_american(home_amer)
    a_best, a_worst = _best_worst_american(away_amer)
    return GameOdds(
        event_id=event_id,
        sport_key=sport_key,
        commence_time=commence,
        home_team=home,
        away_team=away,
        home_implied_prob=home_med,
        away_implied_prob=away_med,
        n_books=len(home_probs),
        books=tuple(books_used),
        home_best_american=h_best,
        home_worst_american=h_worst,
        away_best_american=a_best,
        away_worst_american=a_worst,
    )


@dataclass
class OddsClient:
    """Read-only Odds API wrapper for moneyline aggregation."""

    api_key: str
    bookmakers: tuple[str, ...] = DEFAULT_BOOKMAKERS
    base_url: str = ODDS_API_BASE
    timeout_s: float = TIMEOUT_S
    budget: OddsBudget | None = None

    @classmethod
    def from_env(cls) -> OddsClient:
        return cls(api_key=os.environ.get("ODDS_API_KEY", ""))

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _ensure_budget(self) -> OddsBudget:
        """Lazily create the shared monthly-budget pacer (one per client)."""
        if self.budget is None:
            self.budget = OddsBudget.from_env()
        return self.budget

    async def fetch_h2h(
        self,
        sport: SportKey,
        *,
        regions: str = "us",
        client: httpx.AsyncClient | None = None,
    ) -> list[GameOdds]:
        """Fetch upcoming H2H moneylines for one sport.

        Returns [] on missing API key, network error, or no events. Logs
        the failure but never raises — the dashboard must keep working
        if Odds API is rate-limited or down.
        """
        if not self.api_key:
            logger.info("ODDS_API_KEY not configured — odds skipped")
            return []
        budget = self._ensure_budget()
        cost = odds_request_cost(regions, "h2h")
        allowed, reason = budget.can_spend(cost)
        if not allowed:
            logger.info("Odds API budget gate — %s skipped: %s", sport.value, reason)
            return []
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                headers={"User-Agent": "Sibyl-Sports/1.0"},
                timeout=httpx.Timeout(self.timeout_s),
            )
        try:
            url = f"{self.base_url}/sports/{sport.value}/odds"
            params = {
                "apiKey": self.api_key,
                "regions": regions,
                "markets": "h2h",
                "oddsFormat": "american",
                "bookmakers": ",".join(self.bookmakers),
            }
            try:
                r = await client.get(url, params=params)
                r.raise_for_status()
            except httpx.HTTPStatusError as exc:
                # 401 "out of usage credits" / 429 rate-limit → latch the budget
                # so we stop hammering a dead quota for the rest of the month.
                if exc.response.status_code in (401, 429):
                    budget.mark_exhausted()
                logger.warning(
                    "Odds API HTTP %s for %s: %s",
                    exc.response.status_code,
                    sport.value,
                    exc.response.text[:200],
                )
                return []
            except httpx.HTTPError as exc:
                logger.warning("Odds API request failed for %s: %s", sport.value, exc)
                return []

            budget.record(
                remaining=_header_int(r, "x-requests-remaining"),
                used=_header_int(r, "x-requests-used"),
                cost_spent=cost,
            )
            data = r.json()
            if not isinstance(data, list):
                logger.warning("Odds API returned non-list for %s", sport.value)
                return []

            book_filter = {b.lower() for b in self.bookmakers} if self.bookmakers else None
            return [
                g
                for g in (_parse_event(event, sport.value, book_filter) for event in data)
                if g is not None
            ]
        finally:
            if owns_client:
                await client.aclose()

    async def fetch_all(
        self,
        sports: tuple[SportKey, ...] = tuple(SportKey),
    ) -> dict[SportKey, list[GameOdds]]:
        """Fetch h2h odds for multiple sports concurrently."""
        async with httpx.AsyncClient(
            headers={"User-Agent": "Sibyl-Sports/1.0"},
            timeout=httpx.Timeout(self.timeout_s),
        ) as client:
            results = await asyncio.gather(
                *[self.fetch_h2h(s, client=client) for s in sports],
                return_exceptions=True,
            )
        out: dict[SportKey, list[GameOdds]] = {}
        for sport, res in zip(sports, results, strict=True):
            if isinstance(res, BaseException):
                logger.warning("Odds fetch for %s raised: %s", sport.value, res)
                out[sport] = []
            else:
                out[sport] = res
        return out
