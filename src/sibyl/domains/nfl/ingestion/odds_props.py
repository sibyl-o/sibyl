"""The Odds API player-prop lines → nfl_prop_odds_lines (spec P0-7b).

Props are per-EVENT endpoints (10 credits × markets × regions each), so every
call goes through a CreditBudget with a HARD cap; exhausting it raises, it
never silently truncates (log what was dropped). Historical props exist from
2023-05-03 at 5-minute snapshots.

The writer also joins each parsed line to the ladder observer's game_key
(``enrich_lines``) and to a roster gsis_id (``resolve_odds_player``) so
Task 11's paired read can key straight off ``nfl_prop_ladder_snapshots``
without a second resolution pass.
"""

from __future__ import annotations

import logging
import re
from dataclasses import astuple, dataclass, replace
from datetime import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

import httpx
from psycopg2.extras import execute_values

from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig
from sibyl.domains.nfl.teams import FULL_NAME_TO_CODE, team_for_db

logger = logging.getLogger(__name__)

# The Odds API serves each prop twice: `player_pass_yds` is the ONE headline line
# per book, `player_pass_yds_alternate` is the full ladder of strikes around it.
# The funded 2025 pull (pre-registration §1(b), spec §6) buys the ALTERNATE
# markets — a single line cannot be scored against a Kalshi rung ladder — and
# without these keys `parse_prop_lines` matched nothing and returned [] for every
# funded event (Ruling 17). `player_anytime_td` has no alternate variant.
MARKET_TO_STAT = {
    "player_pass_yds": "passing_yards",
    "player_pass_yds_alternate": "passing_yards",
    "player_reception_yds": "receiving_yards",
    "player_reception_yds_alternate": "receiving_yards",
    "player_rush_yds": "rushing_yards",
    "player_rush_yds_alternate": "rushing_yards",
    "player_receptions": "receptions",
    "player_receptions_alternate": "receptions",
    "player_pass_tds": "passing_tds",
    "player_pass_tds_alternate": "passing_tds",
    "player_anytime_td": "touchdowns",
}

_EASTERN = ZoneInfo("America/New_York")

# Locale-independent month abbreviation (never rely on strftime("%b") — a
# process-wide locale.setlocale() elsewhere would silently corrupt game_key).
_MONTH_ABBR = (
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
)


class BudgetExhausted(RuntimeError):
    pass


@dataclass
class CreditBudget:
    """Hard cap on credits spent by THIS run; `x-requests-remaining` is authoritative."""

    hard_cap: int
    initial_remaining: int | None = None  # from a first cheap call's header
    spent: int = 0

    def charge(self, n: int) -> None:
        if self.spent + n > self.hard_cap:
            raise BudgetExhausted(
                f"credit cap {self.hard_cap} would be exceeded (spent {self.spent}, +{n})"
            )
        self.spent += n

    # Deliberately a one-way ratchet: `spent` only ever moves UP toward the venue's
    # number (fail-closed) — a header implying LESS was spent never lowers it.
    def reconcile(self, remaining_header: str | None) -> None:
        if remaining_header is None or self.initial_remaining is None:
            return
        try:
            actual = self.initial_remaining - int(remaining_header)
        except ValueError:
            return
        if actual > self.spent:
            logger.warning(
                "odds api credit drift: venue says %d spent, budget thought %d — correcting",
                actual,
                self.spent,
            )
            self.spent = actual
        if self.spent > self.hard_cap:
            raise BudgetExhausted(f"venue-reported spend {self.spent} exceeds cap {self.hard_cap}")


def american_to_prob(price: int | str) -> float:
    p = int(str(price).replace("−", "-"))  # unicode minus guard (U+2212 MINUS SIGN)
    return 100.0 / (p + 100.0) if p > 0 else -p / (-p + 100.0)


def devig_over(over_price: int, under_price: int) -> float:
    qo, qu = american_to_prob(over_price), american_to_prob(under_price)
    return qo / (qo + qu)


@dataclass(frozen=True)
class OddsLine:
    captured_at: datetime
    event_id: str
    player_name: str
    stat: str
    bookmaker: str
    line: float
    over_price: int
    under_price: int
    source: str
    game_key: str | None = None
    gsis_id: str | None = None


def new_parse_census() -> dict[str, Any]:
    """The empty census `parse_prop_lines` fills. Every drop has a bucket here."""
    return {
        "markets_seen": 0,
        "markets_matched": 0,
        "unmatched_market_keys": {},  # market key -> how many market blocks carried it
        "unpaired_outcomes": 0,  # an Over with no Under (or vice versa) at that (player, line)
        "pointless_markets": 0,  # a market whose outcomes carry no `point` (e.g. anytime TD)
        "lines": 0,
    }


def parse_prop_lines(
    event: dict,
    *,
    captured_at: datetime,
    source: str,
    stat: str,
    census: dict[str, Any] | None = None,
) -> list[OddsLine]:
    """Over/Under pairs for ``stat`` from one event payload.

    Nothing is dropped silently (Ruling 17): pass a ``census`` dict (see
    ``new_parse_census``) and every market key that did not match, every unpaired
    outcome and every point-less market is COUNTED there; one WARNING is logged per
    DISTINCT unmatched market key per call, so a renamed venue key ("we parsed 0
    lines from a 10-credit call") is visible in the journal instead of being
    indistinguishable from an event nobody prices.
    """
    if census is None:
        census = new_parse_census()
    out: list[OddsLine] = []
    wanted = {k for k, v in MARKET_TO_STAT.items() if v == stat}
    unmatched: dict[str, int] = census.setdefault("unmatched_market_keys", {})
    for bk in event.get("bookmakers", []):
        for mk in bk.get("markets", []):
            census["markets_seen"] = census.get("markets_seen", 0) + 1
            mkey = str(mk.get("key"))
            if mk.get("key") not in wanted:
                unmatched[mkey] = unmatched.get(mkey, 0) + 1
                continue
            census["markets_matched"] = census.get("markets_matched", 0) + 1
            pairs: dict[tuple[str, float], dict[str, int]] = {}
            outcomes = list(mk.get("outcomes", []))
            pointed = 0
            for o in outcomes:
                if o.get("point") is None or o.get("description") is None:
                    continue
                pointed += 1
                key = (str(o["description"]), float(o["point"]))
                pairs.setdefault(key, {})[str(o.get("name"))] = int(o["price"])
            if outcomes and pointed == 0:
                # e.g. player_anytime_td: a yes/no market with no strike. Not an error,
                # but it can never produce a ladder rung — count it, never silently 0.
                census["pointless_markets"] = census.get("pointless_markets", 0) + 1
            for (player, line), sides in pairs.items():
                if "Over" not in sides or "Under" not in sides:
                    census["unpaired_outcomes"] = census.get("unpaired_outcomes", 0) + 1
                    continue
                out.append(
                    OddsLine(
                        captured_at,
                        str(event.get("id", "")),
                        player,
                        stat,
                        str(bk.get("key", "")),
                        line,
                        sides["Over"],
                        sides["Under"],
                        source,
                    )
                )
    census["lines"] = census.get("lines", 0) + len(out)
    for dropped_key, n in unmatched.items():
        logger.warning(
            "odds props: market key %r produced no %s lines (%s; %d market block(s), event=%s) "
            "— counted, never silently dropped",
            dropped_key,
            stat,
            (
                f"maps to {MARKET_TO_STAT[dropped_key]}, not this stat"
                if dropped_key in MARKET_TO_STAT
                else "NOT IN MARKET_TO_STAT — venue key drift?"
            ),
            n,
            event.get("id", ""),
        )
    return out


def _resolve_for_game(
    db, *, season: int, home_code: str | None, away_code: str | None, player_name: str
) -> str | None:
    """Try both rosters; a name matching neither or BOTH is unresolved (fail closed)."""
    hits: list[str] = []
    for code in (home_code, away_code):
        if code is None:
            continue
        gid = resolve_odds_player(
            db, season=season, team_db=team_for_db(code), player_name=player_name
        )
        if gid is not None:
            hits.append(gid)
    return hits[0] if len(hits) == 1 else None


def _game_key_for_event(event: dict) -> str | None:
    commence_time = event.get("commence_time")
    home_code = FULL_NAME_TO_CODE.get(str(event.get("home_team", "")))
    away_code = FULL_NAME_TO_CODE.get(str(event.get("away_team", "")))
    if not commence_time or home_code is None or away_code is None:
        return None
    dt = datetime.fromisoformat(str(commence_time).replace("Z", "+00:00"))
    local = dt.astimezone(_EASTERN)
    mon = _MONTH_ABBR[local.month - 1]
    return f"{local.year}-{mon}{local.day:02d}-{away_code}{home_code}"


def enrich_lines(rows: list[OddsLine], *, event: dict, db, season: int) -> list[OddsLine]:
    """Stamp game_key + gsis_id at write time so Task 11 can join directly."""
    game_key = _game_key_for_event(event)
    home_code = FULL_NAME_TO_CODE.get(str(event.get("home_team", "")))
    away_code = FULL_NAME_TO_CODE.get(str(event.get("away_team", "")))
    out: list[OddsLine] = []
    for r in rows:
        gsis_id = _resolve_for_game(
            db, season=season, home_code=home_code, away_code=away_code, player_name=r.player_name
        )
        out.append(replace(r, game_key=game_key, gsis_id=gsis_id))
    return out


_SQL = """
INSERT INTO nfl_prop_odds_lines
    (captured_at, event_id, player_name, stat, bookmaker, line, over_price, under_price, source,
     game_key, gsis_id)
VALUES %s
ON CONFLICT DO NOTHING
"""


def write_odds_lines(db, rows: list[OddsLine]) -> int:
    if not rows:
        return 0
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _SQL, [astuple(r) for r in rows], page_size=500)
        conn.commit()
    return len(rows)


# The Odds API authenticates by QUERY PARAMETER, so the key is inside every URL this
# module builds — and httpx logs "HTTP Request: GET <full URL>" at INFO while
# raise_for_status() embeds the same URL in HTTPStatusError. Both shipped scripts run
# logging.basicConfig(level=INFO), so the key would reach journald verbatim (Ruling 23).
_APIKEY_IN_URL = re.compile(r"(apiKey=)[^&\s'\"<>]+")


def scrub_api_key(text: str) -> str:
    """Replace every ``apiKey=<value>`` with ``apiKey=***``. Pure; safe on any string."""
    return _APIKEY_IN_URL.sub(r"\1***", text)


def raise_for_status_scrubbed(response: httpx.Response) -> None:
    """``response.raise_for_status()`` with the key redacted from the error message.

    Still RAISES — this only rewrites the message. ``from None`` is deliberate: chaining
    would print the original (unscrubbed) exception above this one in the traceback.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise httpx.HTTPStatusError(
            scrub_api_key(str(exc)), request=exc.request, response=exc.response
        ) from None


def make_odds_client() -> httpx.AsyncClient:
    """Plain httpx — The Odds API is unsigned; NEVER route through KalshiClient."""
    # httpx logs the full request URL at INFO; the key lives in that URL. WARNING keeps
    # the transport's real problems visible without printing credentials.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return httpx.AsyncClient(timeout=httpx.Timeout(30.0))


async def fetch_event_props(
    client: httpx.AsyncClient,
    cfg: OddsConfig,
    event_id: str,
    *,
    markets: tuple[str, ...] = ("player_pass_yds_alternate",),
    regions: str = "us",
    budget: CreditBudget,
    date: str | None = None,
) -> dict:
    # Default = the ALTERNATE ladder only. The tariff multiplies by len(markets), so
    # requesting the headline line alongside it doubles the spend for one extra rung
    # (Ruling 17) — ask for both only deliberately, per call.
    n_regions = len(regions.split(","))
    cost = (10 if date else 1) * len(markets) * n_regions  # venue tariff: historical = 10x live
    if budget.spent + cost > budget.hard_cap:  # pre-check so a capped run never fires the call
        raise BudgetExhausted(
            f"credit cap {budget.hard_cap} would be exceeded (spent {budget.spent}, +{cost})"
        )
    base = f"{cfg.base_url}/historical" if date else cfg.base_url
    url = f"{base}/sports/{cfg.sport}/events/{event_id}/odds"
    params = {
        "apiKey": cfg.api_key,
        "regions": regions,
        "markets": ",".join(markets),
        "oddsFormat": "american",
        "dateFormat": "iso",
    }
    if date:
        params["date"] = date
    r = await client.get(url, params=params)
    raise_for_status_scrubbed(r)
    budget.charge(cost)  # charged only on success; failed calls are not billed by the venue
    budget.reconcile(r.headers.get("x-requests-remaining"))
    logger.info(
        "odds api remaining=%s used=%s",
        r.headers.get("x-requests-remaining"),
        r.headers.get("x-requests-used"),
    )
    data: dict[str, Any] = r.json()
    return cast(dict, data.get("data", data))  # historical wraps in {"timestamp":..,"data":{...}}


_RESOLVE_ODDS_PLAYER_SQL = """
SELECT DISTINCT ON (gsis_id) gsis_id, full_name FROM rosters_weekly
WHERE season = %s AND team = %s ORDER BY gsis_id, week DESC
"""


def resolve_odds_player(db, *, season: int, team_db: str, player_name: str) -> str | None:
    """Exact normalised full-name match within (season, team); ambiguity → None (fail closed)."""
    want = "".join(ch for ch in player_name.upper() if ch.isalpha())
    hits = [
        r["gsis_id"]
        for r in db.fetch_all_dicts(_RESOLVE_ODDS_PLAYER_SQL, (season, team_db))
        if "".join(ch for ch in (r.get("full_name") or "").upper() if ch.isalpha()) == want
    ]
    return hits[0] if len(hits) == 1 else None


async def fetch_event_ids_for_date(
    client: httpx.AsyncClient, cfg: OddsConfig, date: str
) -> list[dict]:
    url = f"{cfg.base_url}/historical/sports/{cfg.sport}/events"
    r = await client.get(url, params={"apiKey": cfg.api_key, "date": date, "dateFormat": "iso"})
    raise_for_status_scrubbed(r)
    data = r.json()
    return list(data.get("data", data))
