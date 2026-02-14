"""
NFL contract ID parser for Kalshi prediction markets.

Parses KXNFL-* contract IDs into structured metadata:
    Win:    KXNFL-{YY}-WIN-{TEAM}
    Spread: KXNFL-{YY}-SPREAD-{HOME}-{AWAY}-{LINE}
    Total:  KXNFL-{YY}-TOTAL-{HOME}-{AWAY}-{LINE}

Usage:
    from sibyl.domains.nfl.parser import NFLContractParser

    parser = NFLContractParser()
    if parser.can_handle("KXNFL-26-WIN-KC"):
        meta = parser.parse("KXNFL-26-WIN-KC")
        print(meta.extra["team"])  # "KC"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# Prefix that identifies NFL contracts on Kalshi
NFL_PREFIX = "KXNFL"

# Contract ID patterns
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


class NFLContractParser(ContractParser):
    """Parses Kalshi NFL contract IDs into structured metadata.

    Supports win, spread, and total contract types. Returns None for
    unrecognized patterns (even if the prefix matched).
    """

    def can_handle(self, contract_id: str) -> bool:
        """Check if this is an NFL contract (starts with KXNFL)."""
        return contract_id.upper().startswith(NFL_PREFIX)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse an NFL contract ID into metadata.

        Extra fields:
            team: str — Primary team (for win contracts)
            home_team: str — Home team
            away_team: str — Away team
            season: int — Season year (e.g., 2026)
            line: float | None — Spread or total line
            game_key: str — Unique key for caching predictions
        """
        # Win market: KXNFL-26-WIN-KC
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

        # Spread market: KXNFL-26-SPREAD-KC-BUF-3.5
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

        # Total market: KXNFL-26-TOTAL-KC-BUF-47.5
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

        return None
