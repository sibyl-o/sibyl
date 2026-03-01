"""
MLB contract ID parser for Kalshi prediction markets.

Parses Kalshi MLB contract IDs into structured metadata:

Game-level (during season):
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

from sibyl.domains.base import ContractMetadata, ContractParser

# All prefixes that identify MLB contracts on Kalshi.
MLB_PREFIX = "KXMLB"

# ---------------------------------------------------------------------------
# Game-level patterns
# ---------------------------------------------------------------------------
_WIN_PATTERN = re.compile(
    r"KXMLB-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE
)
# Spread line can be negative (e.g. -1.5) or positive (e.g. 1.5)
_SPREAD_PATTERN = re.compile(
    r"KXMLB-(\d{2})-SPREAD-([A-Z]{2,3})-([-+]?[\d.]+)$", re.IGNORECASE
)
# Total: direction prefix O/U followed by line (e.g. O8.5, U7.0)
_TOTAL_PATTERN = re.compile(
    r"KXMLB-(\d{2})-TOTAL-([OU])([\d.]+)$", re.IGNORECASE
)

# ---------------------------------------------------------------------------
# Futures patterns
# ---------------------------------------------------------------------------
_WS_PATTERN = re.compile(
    r"KXMLB-(\d{2})-WS-([A-Z]{2,3})$", re.IGNORECASE
)
# Kalshi uses short form KXMLB-{YY}-{TEAM} (no WS segment) for World Series.
# Must be checked AFTER all more-specific patterns to avoid false matches.
_WS_SHORT_PATTERN = re.compile(
    r"KXMLB-(\d{2})-([A-Z]{2,3})$", re.IGNORECASE
)
_PENNANT_PATTERN = re.compile(
    r"KXMLB-(\d{2})-PENNANT-(AL|NL)-([A-Z]{2,3})$", re.IGNORECASE
)
_DIV_PATTERN = re.compile(
    r"KXMLB-(\d{2})-DIV-([A-Z0-9]+)-([A-Z]{2,3})$", re.IGNORECASE
)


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
        # --- Game-level markets ---

        m = _WIN_PATTERN.match(contract_id)
        if m:
            year = 2000 + int(m.group(1))
            team = m.group(2).upper()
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
            team = m.group(2).upper()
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
            team = m.group(2).upper()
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
            team = m.group(3).upper()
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
            team = m.group(3).upper()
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
            team = m.group(2).upper()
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
