"""Kalshi NFL player-prop ticker grammar (verified live 2026-08-29).

``KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350``
  {SERIES}-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}{INITIAL}{SURNAME}{JERSEY}-{RUNG}

The rung ``350`` means ``floor_strike = 349.5`` (``350+``). Team codes are
2-3 letters concatenated with no separator, so the AWAYHOME blob and the
TEAM prefix of the player token are both resolved against the canonical
team set — never guessed. ``LA``/``LAC`` (and any pair where one code is a
prefix of the other) is flagged ``team_ambiguous`` and left to the roster
resolver (players.py), which has jersey + surname to disambiguate.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date

from sibyl.domains.base import ContractMetadata, ContractParser
from sibyl.domains.nfl.teams import VALID_TEAMS
from sibyl.domains.nfl_props.series import PropSeries, load_series

# Own month map — the NFL parser has one under a private name; do not couple to it.
_MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# Kalshi PROP tickers spell Jacksonville JAC and the Rams LAR (not nflreadr's JAX/LA),
# but Washington WAS, the nflreadr form (gmk 2026-10-19: 0 of 120 prop game_keys use WSH,
# 7 use WAS). VALID_TEAMS already holds JAX/WAS/LA/LAR; JAC is added for Kalshi, and WSH
# stays accepted defensively. players.py maps to the DB form via team_for_db.
KALSHI_TEAM_CODES: frozenset[str] = VALID_TEAMS | frozenset({"JAC", "WSH"})

_TICKER = re.compile(
    r"^(?P<series>KXNFL[A-Z]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<teams>[A-Z]{4,6})"
    r"-(?P<player>[A-Z]{4,})(?P<jersey>\d{1,2})?-(?P<rung>\d+)$"
)


@dataclass(frozen=True)
class PropTicker:
    raw: str
    series: str
    stat: str
    unit: str
    season: int
    game_date: str
    away_team: str
    home_team: str
    game_key: str
    event_ticker: str
    player_key: str
    team: str
    team_ambiguous: bool
    initial: str
    surname: str
    jersey: int | None
    rung: float
    floor_strike: float
    strike_type: str = "greater"

    def extra(self) -> dict:
        d = asdict(self)
        d.pop("raw")
        return d


def _split_teams(blob: str) -> tuple[str, str] | None:
    """AWAYHOME → (away, home) using the canonical team set; None if not exactly one split."""
    hits: list[tuple[str, str]] = []
    for first_len in (2, 3):
        a, h = blob[:first_len], blob[first_len:]
        if 2 <= len(h) <= 3 and a in KALSHI_TEAM_CODES and h in KALSHI_TEAM_CODES:
            hits.append((a, h))
    return hits[0] if len(hits) == 1 else None


def _split_player(token: str, teams: tuple[str, str]) -> tuple[str, bool, str, str] | None:
    """TEAM+INITIAL+SURNAME → (team, ambiguous, initial, surname); prefer the longer team code."""
    cands = [t for t in sorted(set(teams), key=len, reverse=True) if token.startswith(t)]
    cands = [t for t in cands if len(token) - len(t) >= 3]  # initial + ≥2-letter surname
    if not cands:
        return None
    team = cands[0]
    rest = token[len(team) :]
    return team, len(cands) > 1, rest[0], rest[1:]


def _nfl_season(cal_year: int, month: int) -> int:
    """NFL season != calendar year: Jan/Feb games (playoffs, Super Bowl) belong to
    the season that started the previous autumn. rosters_weekly / games /
    player_game_stats all key on the NFL season. ONE definition, shared by the
    market-ticker and event-ticker parsers so they can never disagree."""
    return cal_year - 1 if month <= 2 else cal_year


def parse_prop_ticker(ticker: str, series: dict[str, PropSeries]) -> PropTicker | None:
    m = _TICKER.match(ticker.upper())
    if not m:
        return None
    s = series.get(m.group("series"))
    if s is None:
        return None
    month = _MONTH_MAP.get(m.group("mon"))
    if month is None:
        return None
    teams = _split_teams(m.group("teams"))
    if teams is None:
        return None
    player = _split_player(m.group("player"), teams)
    if player is None:
        return None
    cal_year = 2000 + int(m.group("yy"))
    season = _nfl_season(cal_year, month)
    if season not in s.seasons:
        return None
    team, ambiguous, initial, surname = player
    dd = int(m.group("dd"))
    try:
        date(cal_year, month, dd)  # the same calendar guard event_ticker_season applies
    except ValueError:
        return None
    rung = float(m.group("rung"))
    if rung <= 0:
        return None
    event_ticker = f"{s.ticker}-{m.group('yy')}{m.group('mon')}{m.group('dd')}{m.group('teams')}"
    return PropTicker(
        raw=ticker.upper(),
        series=s.ticker,
        stat=s.stat,
        unit=s.unit,
        season=season,
        game_date=f"{cal_year}-{month:02d}-{dd:02d}",
        away_team=teams[0],
        home_team=teams[1],
        game_key=f"{cal_year}-{m.group('mon')}{dd:02d}-{teams[0]}{teams[1]}",
        event_ticker=event_ticker,
        player_key=m.group("player") + (m.group("jersey") or ""),
        team=team,
        team_ambiguous=ambiguous,
        initial=initial,
        surname=surname,
        jersey=int(m.group("jersey")) if m.group("jersey") else None,
        rung=rung,
        floor_strike=rung - 0.5,
    )


_EVENT_TICKER = re.compile(
    r"^(?P<series>KXNFL[A-Z]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<teams>[A-Z]{4,6})$"
)


def event_ticker_season(event_ticker: str) -> int | None:
    """The NFL season an EVENT ticker (``KXNFLREC-25NOV30MINSEA``) belongs to, or None.

    The market-ticker grammar above carries the same date token; this reads it
    off the event prefix alone, so a caller can classify an event BEFORE fetching
    its markets — and for events whose markets the venue has already rotated out
    there is no market ticker left to parse anyway. Validation matches
    :func:`parse_prop_ticker` where the token exists: the same month map, the same
    canonical team split, a real calendar date, the same Jan/Feb season rule
    (:func:`_nfl_season`). It does NOT validate the series prefix against the
    configured series — the only caller has already scoped its listing by
    ``series_ticker``. A market ticker (three dash-separated parts) is not an
    event ticker: None. None means "not classifiable", and callers must treat
    that as in-season (fail toward alarm, never away from it).
    """
    m = _EVENT_TICKER.match(event_ticker.upper())
    if not m:
        return None
    month = _MONTH_MAP.get(m.group("mon"))
    if month is None or _split_teams(m.group("teams")) is None:
        return None
    cal_year = 2000 + int(m.group("yy"))
    try:
        date(cal_year, month, int(m.group("dd")))
    except ValueError:
        return None
    return _nfl_season(cal_year, month)


class NFLPropsContractParser(ContractParser):
    """ContractParser for the observer; registered ahead of ``nfl`` in Phase 1."""

    def __init__(self, series: dict[str, PropSeries] | None = None) -> None:
        self._series = series or load_series()

    def can_handle(self, contract_id: str) -> bool:
        return parse_prop_ticker(contract_id, self._series) is not None

    def parse(self, contract_id: str) -> ContractMetadata | None:
        t = parse_prop_ticker(contract_id, self._series)
        if t is None:
            return None
        return ContractMetadata(
            domain="nfl_props", contract_type="player_prop", raw_id=t.raw, extra=t.extra()
        )
