"""Settlement rule engine for Kalshi crypto contracts.

Provides timezone-aware settlement window detection, zone proximity checks,
and edge boost calculations for crypto binary contracts.

Kalshi crypto contracts settle daily at 5:00 PM Eastern Time (ET).
ET respects DST: EST (UTC-5) in winter, EDT (UTC-4) in summer.

Usage:
    from sibyl.domains.crypto.settlement_rules import SettlementRuleEngine

    engine = SettlementRuleEngine(settlement_zone_hours=4.0)
    window = engine.get_settlement_window("KXBTC-260215-T95000")
    if engine.is_in_settlement_zone("KXBTC-260215-T95000"):
        boost = engine.settlement_edge_boost(hours_remaining=1.5, base_confidence=0.85)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ET = ZoneInfo("America/New_York")

# Default settlement hour in Eastern Time (5:00 PM = 17:00)
_DEFAULT_SETTLEMENT_HOUR = 17

# Default observation window: settlement minus 1 hour to settlement
_OBSERVATION_WINDOW_HOURS = 1

# Default oracle source for Kalshi crypto
_DEFAULT_ORACLE = "CoinMarketCap"

# Default price precision in cents ($1 = 100 cents)
_DEFAULT_PRECISION_CENTS = 100

# ---------------------------------------------------------------------------
# Contract ID patterns (reused from parser.py)
# ---------------------------------------------------------------------------

_NUMERIC_PATTERN = re.compile(
    r"KX(BTC|ETH)-(\d{6})-([TB])(\d+(?:\.\d+)?)$", re.IGNORECASE
)

_ALPHA_PATTERN = re.compile(
    r"KX(BTC|ETH)-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(\d{2})(\d{2})-([TB])(\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SettlementWindow:
    """Time window around a contract's settlement event.

    Attributes:
        observation_start: When the settlement observation begins
            (typically 1 hour before settlement).
        observation_end: When settlement resolves (the actual settlement time).
        oracle_source: The price oracle used for settlement
            (e.g., "CoinMarketCap").
        precision_cents: Price precision in cents (100 = $1 granularity).
    """

    observation_start: datetime
    observation_end: datetime
    oracle_source: str
    precision_cents: int


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_settlement_time(contract_id: str) -> datetime | None:
    """Extract the settlement datetime from a contract ID.

    Returns a timezone-aware datetime in Eastern Time, or None if the
    contract ID cannot be parsed as a Kalshi crypto contract.
    """
    # Try numeric format: KXBTC-YYMMDD-T95000
    m = _NUMERIC_PATTERN.match(contract_id)
    if m:
        date_str = m.group(2)  # YYMMDD
        year = 2000 + int(date_str[:2])
        month = int(date_str[2:4])
        day = int(date_str[4:6])
        return datetime(
            year, month, day, _DEFAULT_SETTLEMENT_HOUR, 0, 0, tzinfo=ET,
        )

    # Try alpha format: KXBTC-26FEB2017-B69000
    m = _ALPHA_PATTERN.match(contract_id)
    if m:
        yy = int(m.group(2))
        month_str = m.group(3).upper()
        day = int(m.group(4))
        hour = int(m.group(5))
        year = 2000 + yy
        month = _MONTH_MAP[month_str]
        return datetime(year, month, day, hour, 0, 0, tzinfo=ET)

    return None


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class SettlementRuleEngine:
    """Computes settlement windows and proximity for Kalshi crypto contracts.

    Parameters:
        settlement_zone_hours: How many hours before settlement defines
            the "settlement zone" (default 4.0).
    """

    def __init__(self, settlement_zone_hours: float = 4.0) -> None:
        if settlement_zone_hours <= 0:
            raise ValueError(
                f"settlement_zone_hours must be positive, got {settlement_zone_hours}"
            )
        self.settlement_zone_hours = settlement_zone_hours

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_settlement_window(
        self,
        contract_id: str,
        now: datetime | None = None,
    ) -> SettlementWindow | None:
        """Return the settlement window for a contract, or None if unparseable.

        The window spans from ``observation_start`` (1 hour before settlement)
        to ``observation_end`` (the settlement time itself).
        """
        settlement_time = _parse_settlement_time(contract_id)
        if settlement_time is None:
            return None

        observation_start = settlement_time - timedelta(hours=_OBSERVATION_WINDOW_HOURS)
        return SettlementWindow(
            observation_start=observation_start,
            observation_end=settlement_time,
            oracle_source=_DEFAULT_ORACLE,
            precision_cents=_DEFAULT_PRECISION_CENTS,
        )

    def is_in_settlement_zone(
        self,
        contract_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Return True if *now* is within the settlement zone.

        The settlement zone spans from ``settlement_zone_hours`` before
        settlement to the settlement time (inclusive of the boundary).
        Returns False for unparseable contracts or times after settlement.
        """
        hours = self.hours_to_settlement(contract_id, now)
        if hours is None:
            return False
        # In zone: 0 <= hours_remaining <= zone_hours
        return 0.0 <= hours <= self.settlement_zone_hours

    def hours_to_settlement(
        self,
        contract_id: str,
        now: datetime | None = None,
    ) -> float | None:
        """Return hours until settlement (positive = before, negative = after).

        Returns None if the contract ID cannot be parsed.
        """
        settlement_time = _parse_settlement_time(contract_id)
        if settlement_time is None:
            return None

        if now is None:
            now = datetime.now(tz=UTC)

        # Ensure now is timezone-aware
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        delta = settlement_time - now
        return delta.total_seconds() / 3600.0

    def settlement_edge_boost(
        self,
        hours_remaining: float,
        base_confidence: float,
        boost_factor: float = 0.5,
    ) -> float:
        """Return an edge multiplier that increases near settlement.

        Returns a value in [1.0, 1.0 + boost_factor]:
        - At the zone boundary (hours_remaining == settlement_zone_hours): 1.0
        - At settlement (hours_remaining == 0): 1.0 + boost_factor
        - Linear interpolation in between

        Only boosts when ``base_confidence > 0.7``. Returns 1.0 otherwise.

        Parameters:
            hours_remaining: Hours until settlement (from hours_to_settlement).
            base_confidence: Model confidence in the prediction [0, 1].
            boost_factor: Maximum additional multiplier at settlement time.

        Returns:
            Multiplier for edge scaling.
        """
        # No boost for low-confidence predictions
        if base_confidence <= 0.7:
            return 1.0

        # No boost outside the zone
        if hours_remaining > self.settlement_zone_hours or hours_remaining < 0.0:
            return 1.0

        # Linear interpolation: zone boundary (1.0) → settlement (1.0 + boost_factor)
        fraction = 1.0 - (hours_remaining / self.settlement_zone_hours)
        return 1.0 + boost_factor * fraction
