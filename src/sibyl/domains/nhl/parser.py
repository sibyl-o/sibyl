"""NHL contract ID parser for Kalshi prediction markets.

Parses Kalshi NHL contract IDs into structured metadata:

Game-level:
    Moneyline: KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}
    Puck line: KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-PL-{TEAM}-{LINE}
    Total:     KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-TOTAL-{O|U}{LINE}

Futures:
    Stanley Cup:  KXNHL-{YY}-{TEAM}
    Conference:   KXNHL-{YY}-CONF-{E|W}-{TEAM}
    Division:     KXNHL-{YY}-DIV-{DIV}-{TEAM}

Usage:
    from sibyl.domains.nhl.parser import NHLContractParser

    parser = NHLContractParser()
    if parser.can_handle("KXNHLGAME-26JAN15BOSTOR-BOS"):
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-BOS")
        print(meta.contract_type)  # "moneyline"
        print(meta.extra["team"])  # "BOS"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# Prefixes for NHL contracts on Kalshi.
NHL_GAME_PREFIX = "KXNHLGAME"
NHL_FUTURES_PREFIX = "KXNHL-"

# Game feature frames use NHL API codes. Futures deliberately retain Kalshi
# codes because the bracket simulator stores its results in that vocabulary.
_KALSHI_TO_NHL = {"TB": "TBL", "LA": "LAK", "NJ": "NJD", "SJ": "SJS"}


def _game_teams(blob: str) -> tuple[str, str] | None:
    """Split AWAY+HOME before normalizing; regex greed splits TBBOS as TBB/OS.

    The four Kalshi aliases are the only two-letter NHL team codes. Checking
    them also disambiguates totals, which have no named-team suffix.
    """
    blob = blob.upper()
    for cut in (2, 3):
        away, home = blob[:cut], blob[cut:]
        if not all(len(team) == 3 or team in _KALSHI_TO_NHL for team in (away, home)):
            continue
        away, home = _KALSHI_TO_NHL.get(away, away), _KALSHI_TO_NHL.get(home, home)
        if away != home:
            return away, home
    return None


# Month abbreviation -> integer mapping for date parsing in tickers.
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
# Game-level patterns
# ---------------------------------------------------------------------------
# Moneyline: KXNHLGAME-26JAN15BOSTOR-BOS
_GAME_ML_PATTERN = re.compile(
    r"KXNHLGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z]{2,3})([A-Z]{2,3})-([A-Z]{2,3})$",
    re.IGNORECASE,
)
# Puck line: KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5
_GAME_PL_PATTERN = re.compile(
    r"KXNHLGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z]{2,3})([A-Z]{2,3})"
    r"-PL-([A-Z]{2,3})-([-+]?[\d.]+)$",
    re.IGNORECASE,
)
# Total: KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5
_GAME_TOTAL_PATTERN = re.compile(
    r"KXNHLGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z]{2,3})([A-Z]{2,3})"
    r"-TOTAL-([OU])([\d.]+)$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Futures patterns (check conf/div before cup — more specific first)
# ---------------------------------------------------------------------------
# Conference: KXNHL-26-CONF-E-BOS
_CONF_PATTERN = re.compile(r"KXNHL-(\d{2})-CONF-([EW])-([A-Z]{2,3})$", re.IGNORECASE)
# Division: KXNHL-26-DIV-ATL-BOS
_DIV_PATTERN = re.compile(r"KXNHL-(\d{2})-DIV-([A-Z]{2,4})-([A-Z]{2,3})$", re.IGNORECASE)
# Stanley Cup: KXNHL-26-BOS (must come after conf/div to avoid false match)
_CUP_PATTERN = re.compile(r"KXNHL-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE)


class NHLContractParser(ContractParser):
    """Parses Kalshi NHL contract IDs into structured metadata.

    Supports game-level (moneyline, puck line, total) and futures
    (Stanley Cup, conference, division) contract types.
    Returns None for unrecognized patterns.
    """

    def can_handle(self, contract_id: str) -> bool:
        """Check if this is an NHL contract."""
        uid = contract_id.upper()
        return uid.startswith(NHL_GAME_PREFIX) or uid.startswith(NHL_FUTURES_PREFIX)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse an NHL contract ID into metadata.

        Extra fields always include:
            season: int — Season end year (e.g. 2026)
            game_key: str — Unique key for caching predictions
        """
        # --- Game-level: puck line (check before moneyline) ---
        m = _GAME_PL_PATTERN.match(contract_id)
        if m:
            return self._parse_game_puck_line(m, contract_id)

        # --- Game-level: total (check before moneyline) ---
        m = _GAME_TOTAL_PATTERN.match(contract_id)
        if m:
            return self._parse_game_total(m, contract_id)

        # --- Game-level: moneyline ---
        m = _GAME_ML_PATTERN.match(contract_id)
        if m:
            return self._parse_game_moneyline(m, contract_id)

        # --- Futures: conference (more specific, check before cup) ---
        m = _CONF_PATTERN.match(contract_id)
        if m:
            return self._parse_conference(m, contract_id)

        # --- Futures: division (more specific, check before cup) ---
        m = _DIV_PATTERN.match(contract_id)
        if m:
            return self._parse_division(m, contract_id)

        # --- Futures: Stanley Cup ---
        m = _CUP_PATTERN.match(contract_id)
        if m:
            return self._parse_stanley_cup(m, contract_id)

        return None

    # ------------------------------------------------------------------
    # Game-level parse helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_game_date(yy: str, mon_str: str, dd: str) -> tuple[int, int, str]:
        """Extract (calendar year, NHL season, ISO date) from ticker date parts.

        NHL seasons are labeled by their END year everywhere in this codebase
        (nhl_games.season, plugin._current_nhl_season, data fetcher): a
        Sep-Dec game (Sep = preseason) belongs to season year+1; a Jan-Jun
        game to season year. Jul/Aug have no NHL games (off-season).
        Minting the CALENDAR year here starved the serve path for every
        Oct-Dec game of every season — the plugin loaded end-year frames
        while extractors filtered season == calendar year → EMPTY → all 54
        features NaN (MLB/NHL campaign P0 showstopper).
        """
        year = 2000 + int(yy)
        month = _MONTH_MAP.get(mon_str.upper(), 1)
        season = year + 1 if month >= 9 else year
        return year, season, f"{year}-{month:02d}-{int(dd):02d}"

    def _parse_game_moneyline(self, m: re.Match[str], raw_id: str) -> ContractMetadata | None:
        year, season, game_date = self._parse_game_date(m.group(1), m.group(2), m.group(3))
        teams = _game_teams(m.group(4) + m.group(5))
        team = _KALSHI_TO_NHL.get(m.group(6).upper(), m.group(6).upper())
        if teams is None or team not in teams:
            return None
        away, home = teams
        return ContractMetadata(
            domain="nhl",
            contract_type="moneyline",
            raw_id=raw_id,
            extra={
                "team": team,
                "home_team": home,
                "away_team": away,
                "season": season,
                "game_date": game_date,
                "is_home": team == home,
                "game_key": f"{year}-{m.group(2).upper()}{int(m.group(3)):02d}-{away}{home}",
            },
        )

    def _parse_game_puck_line(self, m: re.Match[str], raw_id: str) -> ContractMetadata | None:
        year, season, game_date = self._parse_game_date(m.group(1), m.group(2), m.group(3))
        teams = _game_teams(m.group(4) + m.group(5))
        team = _KALSHI_TO_NHL.get(m.group(6).upper(), m.group(6).upper())
        if teams is None or team not in teams:
            return None
        away, home = teams
        line = float(m.group(7))
        return ContractMetadata(
            domain="nhl",
            contract_type="puck_line",
            raw_id=raw_id,
            extra={
                "team": team,
                "home_team": home,
                "away_team": away,
                "line": line,
                "season": season,
                "game_date": game_date,
                "is_home": team == home,
                "game_key": f"{year}-{m.group(2).upper()}{int(m.group(3)):02d}-{away}{home}",
            },
        )

    def _parse_game_total(self, m: re.Match[str], raw_id: str) -> ContractMetadata | None:
        year, season, game_date = self._parse_game_date(m.group(1), m.group(2), m.group(3))
        teams = _game_teams(m.group(4) + m.group(5))
        if teams is None:
            return None
        away, home = teams
        direction_char = m.group(6).upper()
        line = float(m.group(7))
        return ContractMetadata(
            domain="nhl",
            contract_type="total",
            raw_id=raw_id,
            extra={
                "home_team": home,
                "away_team": away,
                "line": line,
                "direction": "over" if direction_char == "O" else "under",
                "season": season,
                "game_date": game_date,
                "game_key": f"{year}-{m.group(2).upper()}{int(m.group(3)):02d}-{away}{home}",
            },
        )

    # ------------------------------------------------------------------
    # Futures parse helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_stanley_cup(m: re.Match[str], raw_id: str) -> ContractMetadata:
        year = 2000 + int(m.group(1))
        team = m.group(2).upper()
        return ContractMetadata(
            domain="nhl",
            contract_type="stanley_cup",
            raw_id=raw_id,
            extra={
                "team": team,
                "season": year,
                "game_key": f"{year}-CUP-{team}",
            },
        )

    @staticmethod
    def _parse_conference(m: re.Match[str], raw_id: str) -> ContractMetadata:
        year = 2000 + int(m.group(1))
        conf = m.group(2).upper()
        team = m.group(3).upper()
        return ContractMetadata(
            domain="nhl",
            contract_type="conference",
            raw_id=raw_id,
            extra={
                "team": team,
                "conference": conf,
                "season": year,
                "game_key": f"{year}-CONF-{conf}-{team}",
            },
        )

    @staticmethod
    def _parse_division(m: re.Match[str], raw_id: str) -> ContractMetadata:
        year = 2000 + int(m.group(1))
        div = m.group(2).upper()
        team = m.group(3).upper()
        return ContractMetadata(
            domain="nhl",
            contract_type="division",
            raw_id=raw_id,
            extra={
                "team": team,
                "division": div,
                "season": year,
                "game_key": f"{year}-DIV-{div}-{team}",
            },
        )
