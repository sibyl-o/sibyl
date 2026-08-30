"""
NFL contract ID parser for Kalshi prediction markets.

Parses Kalshi NFL contract IDs into structured metadata:

Game-level moneyline (during season):
    KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}

    Example: KXNFLGAME-26SEP08KCBAL-KC
      YY=26, MON=SEP, DD=08, AWAY=KC, HOME=BAL, TEAM=KC

Legacy game-level (KXNFL-* series):
    Win:    KXNFL-{YY}-WIN-{TEAM}
    Spread: KXNFL-{YY}-SPREAD-{HOME}-{AWAY}-{LINE}
    Total:  KXNFL-{YY}-TOTAL-{HOME}-{AWAY}-{LINE}

Futures (year-round):
    Super Bowl:         KXSB-{YY}-{TEAM}
    AFC Championship:   KXAFC-{YY}-{TEAM}
    NFC Championship:   KXNFC-{YY}-{TEAM}
    Division winner:    KXNFLDIV-{YY}-{DIVISION}-{TEAM}
    MVP:                KXNFLMVP-{YY}-{PLAYER_SLUG}
    Win total:          KXNFL-{YY}-WINTOTAL-{TEAM}-{O|U}{LINE}

Usage:
    from sibyl.domains.nfl.parser import NFLContractParser

    parser = NFLContractParser()
    if parser.can_handle("KXNFLGAME-26SEP08KCBAL-KC"):
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-KC")
        print(meta.contract_type)  # "moneyline"
        print(meta.extra["team"])  # "KC"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# Prefixes this parser ACTUALLY parses. Deliberately no bare "KXNFL": Kalshi's
# player-prop series (KXNFLPASSYDS, KXNFLRECYDS, …) share that prefix and were
# being claimed here, then parse() returned None → contract silently unroutable
# (spec 2026-08-29-nfl-player-props-design §3). "KXNFL-" (with the hyphen) keeps
# the legacy KXNFL-{YY}-WIN/SPREAD/TOTAL family; KXNFLDIV/KXNFLMVP are explicit.
NFL_PREFIXES = (
    "KXNFLGAME",
    "KXNFL-",
    "KXNFLDIV",
    "KXNFLMVP",
    "KXNFLPREPACK",
    "KXSB",
    "KXAFC",
    "KXNFC",
)

# Contract classes with NO per-game start time BY CONSTRUCTION: the outcome is
# decided by a SEASON (the postseason bracket / the 17-game record), not by one
# kickoff, so there is no kickoff to look up and none to guard against.
#
# Why this is exported rather than re-derived at each call site: the legacy
# ``KXNFL-{YY}-WIN-{TEAM}`` branch below FABRICATES ``home_team=<team>`` and
# ``away_team=""`` (the contract id alone cannot say whether a KXNFL-* ticker is
# season- or game-scoped, so those fields are a best-effort shim), which makes a
# season future look game-shaped to anything that inspects them. Two consumers
# must not be fooled:
#   * ``cli/factory.py::_make_nfl_settler`` — these can never resolve against
#     ``games`` final scores; only Kalshi's authoritative ``result`` settles them.
#   * ``execution/live_trader.py::_resolve_nfl_game_start`` — the lookahead guard
#     is INAPPLICABLE to a non-game, and must not confuse it with a kickoff lookup
#     that FAILED (which stays fail-closed).
# Deliberately EXCLUDES ``spread``/``total``: those are dateless but they ARE
# games, so their start is merely unresolvable — fail-closed is correct for them.
SEASON_SCOPED_CONTRACT_TYPES = frozenset(
    {
        "win",  # legacy KXNFL-{YY}-WIN-{TEAM} season future
        "win_total",
        "super_bowl",
        "afc_championship",
        "nfc_championship",
        "division",
        "mvp",
    }
)

# Month abbreviation -> integer mapping for date parsing in KXNFLGAME tickers.
_MONTH_MAP: dict[str, int] = {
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

# ---------------------------------------------------------------------------
# Game-level moneyline pattern (KXNFLGAME-*)
# Format: KXNFLGAME-{YY}{MON}{DD}{AWAYHOME}-{TEAM}
# Example: KXNFLGAME-26SEP08KCBAL-KC  (KC away, BAL home, YES on KC)
#
# NFL uses 2- and 3-letter team codes (KC, SF, GB, BUF, PHI …) so the
# concatenated AWAYHOME blob (4-6 chars) is ambiguous without knowing which
# teams are playing.  We capture the entire blob as a single group and use
# the trailing -TEAM outcome to disambiguate at parse time.
# ---------------------------------------------------------------------------
_GAME_ML_PATTERN = re.compile(
    r"KXNFLGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z]{4,6})-([A-Z]{2,3})$",
    re.IGNORECASE,
)


def _split_teams(teams_blob: str, known_team: str) -> tuple[str, str] | None:
    """Split a concatenated AWAYHOME blob into (away, home) using a known team.

    NFL team codes are 2 or 3 letters, so the blob is 4-6 chars.  We iterate
    over the two valid cut points and pick the one that yields the known_team
    as either away or home.  Returns None if no consistent split is found.
    """
    upper_blob = teams_blob.upper()
    upper_known = known_team.upper()
    n = len(upper_blob)
    for first_len in (2, 3):
        second_len = n - first_len
        if second_len < 2 or second_len > 3:
            continue
        first = upper_blob[:first_len]
        second = upper_blob[first_len:]
        if first == upper_known or second == upper_known:
            return first, second
    return None


# ---------------------------------------------------------------------------
# Game-level patterns (KXNFL-*)
# ---------------------------------------------------------------------------
_WIN_PATTERN = re.compile(r"KXNFL-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE)
_SPREAD_PATTERN = re.compile(
    r"KXNFL-(\d{2})-SPREAD-([A-Z]{2,3})-([A-Z]{2,3})-([+-]?\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)
_TOTAL_PATTERN = re.compile(
    r"KXNFL-(\d{2})-TOTAL-([A-Z]{2,3})-([A-Z]{2,3})-([\d.]+)$",
    re.IGNORECASE,
)
_WINTOTAL_PATTERN = re.compile(
    r"KXNFL-(\d{2})-WINTOTAL-([A-Z]{2,3})-([OU])([\d.]+)$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Futures patterns (KXSB-*, KXAFC-*, KXNFC-*, KXNFLDIV-*, KXNFLMVP-*)
# ---------------------------------------------------------------------------
_SB_PATTERN = re.compile(r"KXSB-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE)
_AFC_PATTERN = re.compile(r"KXAFC-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE)
_NFC_PATTERN = re.compile(r"KXNFC-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE)
_DIV_PATTERN = re.compile(r"KXNFLDIV-(\d{2})-([A-Z]+)-([A-Z]{2,3})$", re.IGNORECASE)
_MVP_PATTERN = re.compile(r"KXNFLMVP-(\d{2})-(.+)$", re.IGNORECASE)


class NFLContractParser(ContractParser):
    """Parses Kalshi NFL contract IDs into structured metadata.

    Supports game-level moneyline (KXNFLGAME-*), legacy game-level
    (win/spread/total/win-total via KXNFL-*), and futures (Super Bowl,
    AFC/NFC championship, division, MVP) contract types.
    Returns None for unrecognized patterns.
    """

    def can_handle(self, contract_id: str) -> bool:
        """Check if this is an NFL contract."""
        upper = contract_id.upper()
        return any(upper.startswith(prefix) for prefix in NFL_PREFIXES)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse an NFL contract ID into metadata.

        Extra fields vary by contract type but always include:
            season: int — Season year (e.g., 2026)
            game_key: str — Unique key for caching predictions
        """
        # --- KXNFLGAME moneyline (current Kalshi game-ticker format) ---

        m = _GAME_ML_PATTERN.match(contract_id)
        if m:
            yy, mon_str, dd = m.group(1), m.group(2), m.group(3)
            teams_blob = m.group(4)
            team = m.group(5).upper()
            year = 2000 + int(yy)
            month = _MONTH_MAP.get(mon_str.upper())
            if month is None:
                return None
            game_date = f"{year}-{month:02d}-{int(dd):02d}"
            split = _split_teams(teams_blob, team)
            if split is None:
                # Blob can't be resolved with the known team — skip
                return None
            away, home = split
            return ContractMetadata(
                domain="nfl",
                contract_type="moneyline",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "home_team": home,
                    "away_team": away,
                    "season": year,
                    "game_date": game_date,
                    "is_home": team == home,
                    "game_key": f"{year}-{mon_str.upper()}{int(dd):02d}-{away}{home}",
                },
            )

        # --- Legacy game-level markets (KXNFL-* series) ---

        m = _WIN_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="nfl",
                contract_type="win",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "home_team": team,
                    "away_team": "",
                    "season": year,
                    "line": None,
                    "game_key": f"{year}-{team}",
                },
            )

        m = _SPREAD_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            home = m.group(2).upper()
            away = m.group(3).upper()
            line = float(m.group(4))
            return ContractMetadata(
                domain="nfl",
                contract_type="spread",
                raw_id=contract_id,
                extra={
                    "home_team": home,
                    "away_team": away,
                    "season": year,
                    "line": line,
                    "game_key": f"{year}-{home}-{away}",
                },
            )

        m = _TOTAL_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            home = m.group(2).upper()
            away = m.group(3).upper()
            line = float(m.group(4))
            return ContractMetadata(
                domain="nfl",
                contract_type="total",
                raw_id=contract_id,
                extra={
                    "home_team": home,
                    "away_team": away,
                    "season": year,
                    "line": line,
                    "game_key": f"{year}-{home}-{away}",
                },
            )

        m = _WINTOTAL_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            direction = m.group(3).upper()  # "O" or "U"
            line = float(m.group(4))
            return ContractMetadata(
                domain="nfl",
                contract_type="win_total",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "direction": "over" if direction == "O" else "under",
                    "line": line,
                    "game_key": f"{year}-WINTOTAL-{team}-{direction}{line}",
                },
            )

        # --- Futures markets ---

        m = _SB_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="nfl",
                contract_type="super_bowl",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "game_key": f"{year}-SB-{team}",
                },
            )

        m = _AFC_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="nfl",
                contract_type="afc_championship",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "conference": "AFC",
                    "game_key": f"{year}-AFC-{team}",
                },
            )

        m = _NFC_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
            return ContractMetadata(
                domain="nfl",
                contract_type="nfc_championship",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "conference": "NFC",
                    "game_key": f"{year}-NFC-{team}",
                },
            )

        m = _DIV_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            division = m.group(2).upper()
            team = m.group(3).upper()
            return ContractMetadata(
                domain="nfl",
                contract_type="division",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "division": division,
                    "game_key": f"{year}-DIV-{division}-{team}",
                },
            )

        m = _MVP_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            player_slug = m.group(2)
            return ContractMetadata(
                domain="nfl",
                contract_type="mvp",
                raw_id=contract_id,
                extra={
                    "player_slug": player_slug,
                    "season": year,
                    "game_key": f"{year}-MVP-{player_slug}",
                },
            )

        return None
