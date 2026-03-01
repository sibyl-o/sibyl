"""
ForecastEx-specific helpers for IBKR.

ForecastEx is a prediction market exchange accessible through IBKR.
Key differences from Kalshi/Polymarket:
  - Contracts are modeled as OPT (option) security type, exchange FORECASTX
  - BUY-only: cannot sell contracts; to exit, buy the opposing contract
  - Prices are 0.00-1.00 (dollar probability), convert to 1-99 cents
  - Collateral earns ~3.83% APY
  - $0.01 fee per contract pairing

Usage:
    from sibyl.exchanges.ibkr.forecastex import ForecastExHelper

    helper = ForecastExHelper()
    # Convert "exit YES" into "buy NO"
    side, contract = helper.resolve_exit(Side.SELL, "YES-CONTRACT-ID")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.markets.base import Side

logger = logging.getLogger(__name__)


@dataclass
class APYRecord:
    """Track interest earned on ForecastEx collateral."""

    position_value_cents: int
    apy_rate: float = 0.0383  # 3.83% APY
    start_date: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def days_held(self) -> float:
        """Days since position opened."""
        delta = datetime.now(UTC) - self.start_date
        return delta.total_seconds() / 86400

    @property
    def interest_earned_cents(self) -> int:
        """Interest earned in cents (simple daily accrual)."""
        daily_rate = self.apy_rate / 365
        return round(self.position_value_cents * daily_rate * self.days_held)

    @property
    def effective_cost_cents(self) -> int:
        """Position cost after interest earned."""
        return max(0, self.position_value_cents - self.interest_earned_cents)


class ForecastExHelper:
    """Helper for ForecastEx-specific logic.

    ForecastEx is BUY-only — you cannot sell a contract directly.
    To exit a YES position, you must buy the opposing NO contract.
    This helper transparently converts sell intents into buy-opposing.
    """

    # ForecastEx fee: $0.01 per contract pairing
    FEE_PER_PAIRING_CENTS = 1

    def __init__(self) -> None:
        self._apy_tracker: dict[str, APYRecord] = {}

    def resolve_exit(
        self,
        intended_side: Side,
        contract_id: str,
    ) -> tuple[Side, str]:
        """Convert a sell intent into a buy of the opposing contract.

        ForecastEx is BUY-only. To exit:
          - Selling YES → Buy NO (contract_id with YES→NO suffix swap)
          - Selling NO  → Buy YES (contract_id with NO→YES suffix swap)

        For BUY intents, pass through unchanged.

        Args:
            intended_side: The side the strategy wants.
            contract_id: The contract to trade.

        Returns:
            (actual_side, actual_contract_id) — always Side.BUY for ForecastEx.
        """
        if intended_side in (Side.BUY, Side.YES):
            return Side.BUY, contract_id

        # Selling → buy opposing
        opposing = self._get_opposing_contract(contract_id)
        logger.info(
            "ForecastEx BUY-only: converted SELL %s → BUY %s",
            contract_id, opposing,
        )
        return Side.BUY, opposing

    def _get_opposing_contract(self, contract_id: str) -> str:
        """Derive the opposing contract ID.

        ForecastEx contracts typically have YES/NO suffix patterns.
        If the pattern is unclear, append "-opposing" as a fallback.
        """
        cid = contract_id.upper()
        if cid.endswith("-YES"):
            return contract_id[:-4] + "-NO"
        if cid.endswith("-NO"):
            return contract_id[:-3] + "-YES"
        if "-Y-" in cid:
            return contract_id.replace("-Y-", "-N-", 1)
        if "-N-" in cid:
            return contract_id.replace("-N-", "-Y-", 1)
        # Fallback: append opposing marker
        return f"{contract_id}-opposing"

    def track_position(self, contract_id: str, value_cents: int) -> None:
        """Start tracking APY for a new ForecastEx position."""
        self._apy_tracker[contract_id] = APYRecord(
            position_value_cents=value_cents,
        )

    def get_interest_earned(self, contract_id: str) -> int:
        """Get total interest earned on a position in cents."""
        record = self._apy_tracker.get(contract_id)
        if record is None:
            return 0
        return record.interest_earned_cents

    def get_effective_cost(self, contract_id: str) -> int:
        """Get position cost after interest (for P&L calculation)."""
        record = self._apy_tracker.get(contract_id)
        if record is None:
            return 0
        return record.effective_cost_cents

    def apy_carry_advantage_cents(
        self,
        position_value_cents: int,
        holding_days: float,
    ) -> int:
        """Calculate the APY carry advantage in cents.

        Used by SmartOrderRouter to compare ForecastEx vs other venues.
        Longer holding periods make ForecastEx more attractive.
        """
        daily_rate = APYRecord.apy_rate.fget(APYRecord(0)) / 365  # type: ignore[union-attr]
        return round(position_value_cents * daily_rate * holding_days)

    @staticmethod
    def apy_carry_for_value(
        value_cents: int,
        holding_days: float,
        apy_rate: float = 0.0383,
    ) -> int:
        """Static calculation of APY carry in cents."""
        daily_rate = apy_rate / 365
        return round(value_cents * daily_rate * holding_days)
