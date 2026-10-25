"""
Legacy NFL contract parsing — extracted from DirectionalStrategy.

Provides backwards-compatible parsing for the old model interface
(model.predict(home_team=..., away_team=...) -> dict) used in tests
and by HybridStrategy until it's fully migrated to DomainRegistry.

These are private implementation details. New code should use
DomainRegistry.parse_contract() instead.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# Expected patterns for Kalshi NFL contracts
_WIN_PATTERN = re.compile(r"KXNFL-(\d{2})-WIN-([A-Z]{2,3})$", re.IGNORECASE)
_SPREAD_PATTERN = re.compile(
    r"KXNFL-(\d{2})-SPREAD-([A-Z]{2,3})-([A-Z]{2,3})-([\d.+-]+)$",
    re.IGNORECASE,
)
_TOTAL_PATTERN = re.compile(
    r"KXNFL-(\d{2})-TOTAL-([A-Z]{2,3})-([A-Z]{2,3})-([\d.]+)$",
    re.IGNORECASE,
)


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF using math.erfc (no scipy)."""
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


@dataclass
class ParsedContract:
    """Parsed information from a Kalshi NFL contract ID."""

    contract_type: str  # "win", "spread", "total"
    season: int
    home_team: str
    away_team: str
    line: float | None = None

    @property
    def game_key(self) -> str:
        return f"{self.season}-{self.home_team}-{self.away_team}"


@dataclass
class GamePrediction:
    """Cached prediction from a legacy model.predict() call."""

    home_team: str
    away_team: str
    season: int
    week: int
    home_spread: float
    total_points: float
    home_win_probability: float
    spread_std: float
    total_std: float
    features: dict[str, float]
    predicted_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def away_win_probability(self) -> float:
        return 1.0 - self.home_win_probability


def parse_contract_id(contract_id: str) -> ParsedContract | None:
    """Parse a Kalshi NFL contract ID into structured data.

    Returns None if the contract ID doesn't match any known pattern.
    """
    m = _WIN_PATTERN.match(contract_id)
    if m:
        year = 2000 + int(m.group(1))
        team = m.group(2).upper()
        return ParsedContract(
            contract_type="win",
            season=year,
            home_team=team,
            away_team="",
        )

    m = _SPREAD_PATTERN.match(contract_id)
    if m:
        year = 2000 + int(m.group(1))
        home = m.group(2).upper()
        away = m.group(3).upper()
        line = float(m.group(4))
        return ParsedContract(
            contract_type="spread",
            season=year,
            home_team=home,
            away_team=away,
            line=line,
        )

    m = _TOTAL_PATTERN.match(contract_id)
    if m:
        year = 2000 + int(m.group(1))
        home = m.group(2).upper()
        away = m.group(3).upper()
        line = float(m.group(4))
        return ParsedContract(
            contract_type="total",
            season=year,
            home_team=home,
            away_team=away,
            line=line,
        )

    return None


def contract_probability(parsed: ParsedContract, result: dict[str, Any]) -> float | None:
    """Convert a legacy model result dict to probability for a contract type."""
    if parsed.contract_type == "win":
        return float(result.get("home_win_probability", 0.5))

    if parsed.contract_type == "spread":
        if parsed.line is None:
            return None
        spread = float(result.get("home_spread", 0.0))
        std = float(result.get("spread_std", 13.5))
        # parsed.line is the ticker's number read as the HOME book line (negative = home
        # favored), as in domains/nfl/model.py's spread branch; never nflverse
        # spread_close. Its venue meaning is unverified (docs/MODULE_NOTES.md, NFL row).
        prob = _normal_cdf(spread + parsed.line, loc=0, scale=std)  # sign-ok: book line
        return max(0.01, min(0.99, prob))

    if parsed.contract_type == "total":
        if parsed.line is None:
            return None
        total = float(result.get("total_points", 45.0))
        std = float(result.get("total_std", 13.1))
        prob = 1.0 - _normal_cdf(parsed.line, loc=total, scale=std)
        return max(0.01, min(0.99, prob))

    return None
