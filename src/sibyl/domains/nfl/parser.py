"""
NFL contract ID parser for Kalshi prediction markets.

Parses Kalshi NFL contract IDs into structured metadata:

Game-level (during season):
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
    if parser.can_handle("KXSB-26-KC"):
        meta = parser.parse("KXSB-26-KC")
        print(meta.contract_type)  # "super_bowl"
        print(meta.extra["team"])  # "KC"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# All prefixes that identify NFL contracts on Kalshi.
NFL_PREFIXES = ("KXNFL", "KXSB", "KXAFC", "KXNFC")

# ---------------------------------------------------------------------------
# Game-level patterns (KXNFL-*)
# ---------------------------------------------------------------------------
_WIN_PATTERN = re.compile(
    r"KXNFL-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE
)
_SPREAD_PATTERN = re.compile(
    r"KXNFL-(\d{2})-SPREAD-([A-Z]{2,3})-([A-Z]{2,3})-([\d.+-]+)$",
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
_SB_PATTERN = re.compile(
    r"KXSB-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE
)
_AFC_PATTERN = re.compile(
    r"KXAFC-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE
)
_NFC_PATTERN = re.compile(
    r"KXNFC-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE
)
_DIV_PATTERN = re.compile(
    r"KXNFLDIV-(\d{2})-([A-Z]+)-([A-Z]{2,3})$", re.IGNORECASE
)
_MVP_PATTERN = re.compile(
    r"KXNFLMVP-(\d{2})-(.+)$", re.IGNORECASE
)


class NFLContractParser(ContractParser):
    """Parses Kalshi NFL contract IDs into structured metadata.

    Supports game-level (win, spread, total, win-total) and futures
    (Super Bowl, AFC/NFC championship, division, MVP) contract types.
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
        # --- Game-level markets ---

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
