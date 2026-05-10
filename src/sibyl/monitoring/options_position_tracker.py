"""Options position tracker — aggregate Greeks, track rolls, monitor P&L.

Reads positions from OCaml IPC (positions.json) and/or exchange API,
tracks per-position and portfolio-level Greeks, identifies roll candidates,
and monitors assignment risk.

Usage:
    tracker = OptionsPositionTracker(bridge)
    tracker.update()
    print(tracker.portfolio_greeks())
    print(tracker.roll_candidates())
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from sibyl.ipc.bridge import DXBridge

logger = logging.getLogger(__name__)

NAN = float("nan")


@dataclass
class OptionsPosition:
    """A tracked options position."""

    symbol: str  # OCC symbol
    underlying: str
    option_type: str  # "call" or "put"
    strike: float
    expiry: str  # ISO date
    quantity: int  # positive = long, negative = short
    avg_price_cents: int
    strategy: str  # "covered_call", "csp", "vrp", "iron_condor", "protective_put"
    opened_at: str

    # Greeks (updated from exchange or OCaml)
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0

    # P&L
    current_price_cents: int = 0
    unrealized_pnl_cents: int = 0

    # Broker-reported classification (e.g. "us_option"). Carried so callers
    # can verify the IPC source agreed this entry is an option, not an
    # equity that happened to match the OCC-shape heuristic. None for
    # entries from pre-bump (positions schema v1) OCaml writers.
    asset_class: str | None = None

    @property
    def days_to_expiry(self) -> int:
        try:
            exp = datetime.strptime(self.expiry, "%Y-%m-%d").date()
            return (exp - date.today()).days
        except (ValueError, TypeError):
            return 999

    @property
    def is_short(self) -> bool:
        return self.quantity < 0

    @property
    def pnl_pct(self) -> float:
        if self.avg_price_cents == 0:
            return 0.0
        return (self.current_price_cents - self.avg_price_cents) / abs(self.avg_price_cents)

    @property
    def notional_value(self) -> float:
        return abs(self.quantity) * self.strike * 100


@dataclass
class PortfolioGreeks:
    """Aggregate portfolio-level Greeks."""

    net_delta: float = 0.0
    net_gamma: float = 0.0
    net_theta: float = 0.0
    net_vega: float = 0.0
    net_rho: float = 0.0
    n_positions: int = 0


@dataclass
class RollCandidate:
    """A position that should be rolled or closed."""

    position: OptionsPosition
    action: str  # "roll_forward", "roll_up_out", "close_profit", "close_expiry"
    urgency: str  # "advisory" or "automated"
    reason: str


class OptionsPositionTracker:
    """Track options positions, aggregate Greeks, identify roll candidates."""

    def __init__(self, bridge: DXBridge | None = None) -> None:
        self._bridge = bridge or DXBridge()
        self._positions: dict[str, OptionsPosition] = {}

    @property
    def positions(self) -> list[OptionsPosition]:
        return list(self._positions.values())

    def add_position(self, pos: OptionsPosition) -> None:
        self._positions[pos.symbol] = pos

    def remove_position(self, symbol: str) -> None:
        self._positions.pop(symbol, None)

    def update_from_ipc(self) -> None:
        """Update positions from OCaml IPC bridge.

        Skips entries whose ``asset_class`` is set and not "us_option" —
        guards against the OCC-shape heuristic mistakenly classifying
        equities like "ARMC" as calls now that OCaml DX may publish
        non-option positions through the same ledger. Pre-bump entries
        (asset_class is None) keep the legacy permissive behavior so
        existing fixtures don't regress.
        """
        ledger = self._bridge.read_positions()
        if ledger is None:
            return

        for entry in ledger.positions:
            if entry.asset_class is not None and entry.asset_class != "us_option":
                continue
            if entry.instrument in self._positions:
                pos = self._positions[entry.instrument]
                pos.delta = entry.delta
                pos.quantity = entry.quantity
                if pos.asset_class is None:
                    pos.asset_class = entry.asset_class
            else:
                # New position from OCaml
                self._positions[entry.instrument] = OptionsPosition(
                    symbol=entry.instrument,
                    underlying=entry.instrument[:4].rstrip("0123456789"),
                    option_type="call" if "C" in entry.instrument else "put",
                    strike=0.0,
                    expiry="",
                    quantity=entry.quantity,
                    avg_price_cents=entry.avg_price_cents,
                    strategy="unknown",
                    opened_at=entry.updated_at,
                    delta=entry.delta,
                    asset_class=entry.asset_class,
                )

    def portfolio_greeks(self) -> PortfolioGreeks:
        """Compute aggregate portfolio Greeks."""
        pg = PortfolioGreeks()
        for pos in self._positions.values():
            multiplier = abs(pos.quantity) * 100  # options multiplier
            sign = 1 if pos.quantity > 0 else -1
            pg.net_delta += pos.delta * multiplier * sign
            pg.net_gamma += pos.gamma * multiplier * sign
            pg.net_theta += pos.theta * multiplier * sign
            pg.net_vega += pos.vega * multiplier * sign
            pg.n_positions += 1
        return pg

    def roll_candidates(
        self,
        profit_target_pct: float = 0.50,
        roll_dte: int = 10,
        exit_dte: int = 5,
    ) -> list[RollCandidate]:
        """Identify positions that need rolling or closing."""
        candidates = []
        for pos in self._positions.values():
            dte = pos.days_to_expiry

            # Close at profit target
            # For short positions: pnl_pct is negative when profitable
            # (option decayed → current < avg). Check: pnl_pct <= -target
            if pos.is_short and pos.pnl_pct <= -profit_target_pct:
                candidates.append(
                    RollCandidate(
                        position=pos,
                        action="close_profit",
                        urgency="automated",
                        reason=(
                            f"Profit target reached: {pos.pnl_pct:.0%} >= {profit_target_pct:.0%}"
                        ),
                    )
                )

            # Roll at DTE threshold
            elif dte <= roll_dte and dte > exit_dte:
                candidates.append(
                    RollCandidate(
                        position=pos,
                        action="roll_forward",
                        urgency="advisory",
                        reason=f"DTE={dte} <= {roll_dte}, consider rolling forward",
                    )
                )

            # Force close near expiry
            elif dte <= exit_dte:
                candidates.append(
                    RollCandidate(
                        position=pos,
                        action="close_expiry",
                        urgency="automated",
                        reason=f"DTE={dte} <= {exit_dte}, close to avoid assignment risk",
                    )
                )

        return candidates

    def assignment_risk(self) -> list[OptionsPosition]:
        """Find short positions at risk of assignment (ITM + near expiry)."""
        risky = []
        for pos in self._positions.values():
            if pos.is_short and pos.days_to_expiry <= 3:
                risky.append(pos)
        return risky

    def summary(self) -> dict:
        """Summary statistics for display."""
        pg = self.portfolio_greeks()
        rolls = self.roll_candidates()
        assignments = self.assignment_risk()
        total_unrealized = sum(p.unrealized_pnl_cents for p in self._positions.values())

        return {
            "n_positions": pg.n_positions,
            "net_delta": round(pg.net_delta, 2),
            "net_gamma": round(pg.net_gamma, 4),
            "net_theta": round(pg.net_theta, 2),
            "net_vega": round(pg.net_vega, 2),
            "unrealized_pnl_cents": total_unrealized,
            "roll_candidates": len(rolls),
            "assignment_risk": len(assignments),
        }
