"""
MLB contract ID parser for Kalshi prediction markets.

Parses Kalshi MLB contract IDs into structured metadata:

Game-level moneyline (Kalshi KXMLBGAME series):
    Moneyline: KXMLBGAME-{YY}{MON}{DD}{HH}{MM}{AWAY}{HOME}-{TEAM}

Legacy game-level (KXMLB series, generic — no per-game date):
    Win:    KXMLB-{YY}-WIN-{TEAM}
    Spread: KXMLB-{YY}-SPREAD-{TEAM}-{LINE}
    Total:  KXMLB-{YY}-TOTAL-{O|U}{LINE}

Futures (year-round):
    World Series:  KXMLB-{YY}-WS-{TEAM}  (legacy)
                   KXMLB-{YY}-{TEAM}      (Kalshi short form)
    Pennant:       KXMLB-{YY}-PENNANT-{AL|NL}-{TEAM}
    Division:      KXMLB-{YY}-DIV-{DIV}-{TEAM}

Usage:
    from sibyl.domains.mlb.parser import MLBContractParser

    parser = MLBContractParser()
    if parser.can_handle("KXMLB-26-WIN-NYY"):
        meta = parser.parse("KXMLB-26-WIN-NYY")
        print(meta.contract_type)  # "win"
        print(meta.extra["team"])  # "NYY"
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sibyl.domains.base import ContractMetadata, ContractParser

# Kalshi MLB tickers encode the scheduled first pitch in ET (DST-aware); the same
# zone the canonical guard primitive (autopilot.live_secondary.mlb_game_start_utc)
# uses, so the two agree byte-for-byte on a given ticker.
_ET = ZoneInfo("America/New_York")

# All prefixes that identify MLB contracts on Kalshi.
MLB_PREFIX = "KXMLB"

# Kalshi's MLB ticker codes for SEVEN teams differ from the Baseball-Reference
# codes every DB frame is keyed by (``TEAM_MAP`` in ``data/fetcher.py``:
# mlb_games, mlb_game_pitching/batting, rosters). Emitting the raw Kalshi code
# made every join for these teams miss → NaN feature families → the starvation
# guard's honest 0.5/conf-0 stub → the quality gate blocked the contract and it
# vanished from the alpha ledger (P0-3a, 2026-07-24: the "conf-0 subset" was
# exactly the matchups involving ≥1 of these seven). Normalize AT THE PARSE
# BOUNDARY so one canonical (BR) vocabulary flows to the augment join, the
# extractors, the cohort mirror, and live_secondary.
_KALSHI_TO_BR: dict[str, str] = {
    "AZ": "ARI",  # Arizona Diamondbacks
    "ATH": "OAK",  # Athletics
    "KC": "KCR",  # Kansas City Royals
    "SD": "SDP",  # San Diego Padres
    "SF": "SFG",  # San Francisco Giants
    "TB": "TBR",  # Tampa Bay Rays
    "WSH": "WSN",  # Washington Nationals
}


def _br(team: str) -> str:
    """Kalshi ticker team code → the canonical Baseball-Reference code.

    One-way by design: nothing reconstructs a Kalshi ticker from parser
    output (tickers always come from Kalshi API listings; ``game_key`` is a
    process-local cache key), so discarding the raw code is safe.
    """
    return _KALSHI_TO_BR.get(team, team)


# Month abbreviation -> integer mapping for KXMLBGAME date parsing.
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
# Game-level moneyline (KXMLBGAME series)
# ---------------------------------------------------------------------------
# Example: KXMLBGAME-26MAY112210SFLAD-SF
#   26 MAY 11 22:10 ET (first pitch, ET — NOT UTC), away=SF, home=LAD, YES on SF.
# The away+home block is variable length (each team is 2 or 3 chars). We
# disambiguate via the suffix team — see _split_away_home below.
_GAME_ML_PATTERN = re.compile(
    r"KXMLBGAME-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})([A-Z]+)-([A-Z]{2,3})$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Legacy KXMLB game-level patterns
# ---------------------------------------------------------------------------
_WIN_PATTERN = re.compile(r"KXMLB-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE)
# Spread line can be negative (e.g. -1.5) or positive (e.g. 1.5)
_SPREAD_PATTERN = re.compile(r"KXMLB-(\d{2})-SPREAD-([A-Z]{2,3})-([-+]?[\d.]+)$", re.IGNORECASE)
# Total: direction prefix O/U followed by line (e.g. O8.5, U7.0)
_TOTAL_PATTERN = re.compile(r"KXMLB-(\d{2})-TOTAL-([OU])([\d.]+)$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Futures patterns
# ---------------------------------------------------------------------------
_WS_PATTERN = re.compile(r"KXMLB-(\d{2})-WS-([A-Z]{2,3})$", re.IGNORECASE)
# Kalshi uses short form KXMLB-{YY}-{TEAM} (no WS segment) for World Series.
# Must be checked AFTER all more-specific patterns to avoid false matches.
_WS_SHORT_PATTERN = re.compile(r"KXMLB-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE)
_PENNANT_PATTERN = re.compile(r"KXMLB-(\d{2})-PENNANT-(AL|NL)-([A-Z]{2,3})$", re.IGNORECASE)
_DIV_PATTERN = re.compile(r"KXMLB-(\d{2})-DIV-([A-Z0-9]+)-([A-Z]{2,3})$", re.IGNORECASE)


class MLBContractParser(ContractParser):
    """Parses Kalshi MLB contract IDs into structured metadata.

    Supports game-level (win, spread, total) and futures
    (World Series, pennant, division) contract types.
    Returns None for unrecognized patterns.
    """

    def can_handle(self, contract_id: str) -> bool:
        """Check if this is an MLB contract."""
        return contract_id.upper().startswith(MLB_PREFIX)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse an MLB contract ID into metadata.

        Extra fields vary by contract type but always include:
            season: int  — Season year (e.g., 2026)
            game_key: str — Unique key for caching predictions
        """
        # --- KXMLBGAME (per-game moneyline) — most specific, check first ---
        m = _GAME_ML_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            month = _MONTH_MAP.get(m.group(2).upper(), 1)
            day = int(m.group(3))
            hour = int(m.group(4))
            minute = int(m.group(5))
            combined = m.group(6).upper()
            team = m.group(7).upper()
            # Split on the RAW Kalshi codes (the ticker's own vocabulary),
            # THEN normalize everything to BR codes for downstream joins.
            split = self._split_away_home(combined, team)
            if split is None:
                return None
            away, home = _br(split[0]), _br(split[1])
            team = _br(team)
            game_date = f"{year}-{month:02d}-{day:02d}"
            # The ticker's HH:MM is ET, not UTC. Convert to a FULL UTC start (not a
            # lossy HH:MM): astimezone carries the date rollover a late game crossing
            # UTC midnight causes (e.g. 20:10 ET → 00:10 UTC next day), which a
            # time-of-day-only value silently drops. Was mislabeled "game_time_utc".
            try:
                start_utc = datetime(year, month, day, hour, minute, tzinfo=_ET).astimezone(UTC)
                game_start_utc: str | None = start_utc.isoformat()
            except ValueError:
                game_start_utc = None
            return ContractMetadata(
                domain="mlb",
                contract_type="win",  # game moneyline reuses MLB model's "win" path
                raw_id=contract_id,
                extra={
                    "team": team,
                    "home_team": home,
                    "away_team": away,
                    "season": year,
                    "game_date": game_date,
                    "game_start_utc": game_start_utc,  # full tz-aware UTC ISO-8601
                    "is_home": team == home,
                    "game_key": f"{year}-{m.group(2).upper()}{day:02d}-{away}{home}",
                },
            )

        # --- Legacy KXMLB-{YY}-WIN-{TEAM} ---
        m = _WIN_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = _br(m.group(2).upper())
            return ContractMetadata(
                domain="mlb",
                contract_type="win",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "game_key": f"{year}-WIN-{team}",
                },
            )

        m = _SPREAD_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = _br(m.group(2).upper())
            line = float(m.group(3))
            return ContractMetadata(
                domain="mlb",
                contract_type="spread",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "line": line,
                    "game_key": f"{year}-SPREAD-{team}-{line}",
                },
            )

        m = _TOTAL_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            direction_char = m.group(2).upper()  # "O" or "U"
            line = float(m.group(3))
            return ContractMetadata(
                domain="mlb",
                contract_type="total",
                raw_id=contract_id,
                extra={
                    "season": year,
                    "line": line,
                    "direction": "over" if direction_char == "O" else "under",
                    "game_key": f"{year}-TOTAL-{direction_char}{line}",
                },
            )

        # --- Futures markets ---

        m = _WS_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = _br(m.group(2).upper())
            return ContractMetadata(
                domain="mlb",
                contract_type="world_series",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "game_key": f"{year}-WS-{team}",
                },
            )

        m = _PENNANT_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            league = m.group(2).upper()  # "AL" or "NL"
            team = _br(m.group(3).upper())
            return ContractMetadata(
                domain="mlb",
                contract_type="pennant",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "league": league,
                    "season": year,
                    "game_key": f"{year}-PENNANT-{league}-{team}",
                },
            )

        m = _DIV_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            division = m.group(2).upper()
            team = _br(m.group(3).upper())
            return ContractMetadata(
                domain="mlb",
                contract_type="division",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "division": division,
                    "season": year,
                    "game_key": f"{year}-DIV-{division}-{team}",
                },
            )

        # Short-form World Series: KXMLB-26-NYY (Kalshi's actual format).
        # Checked last to avoid matching more specific patterns above.
        m = _WS_SHORT_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = _br(m.group(2).upper())
            return ContractMetadata(
                domain="mlb",
                contract_type="world_series",
                raw_id=contract_id,
                extra={
                    "team": team,
                    "season": year,
                    "game_key": f"{year}-WS-{team}",
                },
            )

        return None

    @staticmethod
    def _split_away_home(combined: str, suffix_team: str) -> tuple[str, str] | None:
        """Split a concatenated AWAY+HOME team block using the suffix team.

        Kalshi's KXMLBGAME ticker concatenates the two team codes (e.g.
        "SFLAD" = SF away, LAD home). Each code is 2 or 3 characters so a
        plain regex can't disambiguate. We use the suffix team — which we
        know is one of the two — as a wedge:

            combined.startswith(suffix) → suffix is the AWAY team
            combined.endswith(suffix)   → suffix is the HOME team

        Returns (away, home) or None if neither side matches (malformed
        ticker, or a team code we don't recognize).
        """
        if combined.startswith(suffix_team):
            other = combined[len(suffix_team) :]
            if 2 <= len(other) <= 3:
                return suffix_team, other
        if combined.endswith(suffix_team):
            other = combined[: len(combined) - len(suffix_team)]
            if 2 <= len(other) <= 3:
                return other, suffix_team
        return None
