"""Layer 2.6 of the risk hierarchy: margin-utilization gate.

Sits between the existing VPIN gate (Layer 2.5) and the LiquidityGate
(Layer 3). Mirrors the dataclass shape of ``LiquidityCheckResult`` and
``LimitCheckResult`` so the orchestrator at ``risk_manager.py`` can wire
it in additively.

For non-futures positions (prediction markets, equities, spot crypto)
this gate is a no-op — ``MarginManager.requirement`` returns zero-margin
requirements for those, so ``would_exceed`` always returns False. Existing
seven-domain code paths therefore see no behavior change.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.markets.base import Position, Side
from sibyl.risk.margin_manager import MarginManager, MarginSnapshot
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class MarginGateResult:
    """Result from the margin gate check (mirrors LiquidityCheckResult shape)."""

    approved: bool
    signal: Signal
    reason: str = ""
    layer: str = "margin_gate"
    utilization_pct: float = 0.0
    free_margin_cents: int = 0
    distance_to_liquidation_pct: float = 0.0
    snapshot: MarginSnapshot | None = None


class MarginGate:
    """Reject opening orders that would push portfolio margin past
    ``MarginManager.config.soft_block_utilization_pct``.

    Closing orders (orders that *reduce* an existing position's notional)
    bypass the check — closing always reduces margin utilization, never
    increases it.
    """

    def __init__(self, manager: MarginManager) -> None:
        self.manager = manager

    def check(
        self,
        signal: Signal,
        positions: list[Position],
        equity_cents: int,
    ) -> MarginGateResult:
        """Validate that opening this signal stays within the margin envelope.

        Args:
            signal: The trade signal proposed by the strategy layer.
            positions: Current open positions across all venues.
            equity_cents: Current portfolio equity in cents.

        Returns:
            MarginGateResult — ``approved`` True iff the new position would
            keep margin utilization below the soft-block threshold.
        """
        # Synthesize the proposed position from the signal so MarginManager
        # can include it in the would-be snapshot. Side mapping mirrors
        # the existing PositionLimitChecker: BUY/YES → long, SELL/NO → short.
        side = signal.side if hasattr(signal, "side") else Side.BUY
        new_position = Position(
            contract_id=signal.contract_id,
            side=side,
            quantity=signal.quantity,
            avg_entry_cents=signal.price_cents,
            multiplier=getattr(signal, "multiplier", 1) or 1,
        )

        # Closing-order shortcut: if the proposed signal opposes an existing
        # position on the same contract id, this is a reduce/close, not an
        # open. Skip the margin check.
        if self._is_closing(signal, positions):
            snap = self.manager.snapshot(positions, equity_cents)
            return MarginGateResult(
                approved=True,
                signal=signal,
                reason="closing_order_bypass",
                snapshot=snap,
            )

        blocked, reason = self.manager.would_exceed(positions, new_position, equity_cents)
        snapshot = self.manager.snapshot([*positions, new_position], equity_cents)

        if blocked:
            logger.warning(
                "MarginGate blocked %s: %s; would push utilization to %.1f%% (limit %.1f%%)",
                signal.contract_id,
                reason,
                snapshot.margin_utilization_pct * 100,
                self.manager.config.soft_block_utilization_pct * 100,
            )
            return MarginGateResult(
                approved=False,
                signal=signal,
                reason=reason,
                utilization_pct=snapshot.margin_utilization_pct,
                free_margin_cents=snapshot.free_margin_cents,
                distance_to_liquidation_pct=snapshot.distance_to_liquidation_pct,
                snapshot=snapshot,
            )

        # Warning band — approve but log so the operator sees the trajectory
        if snapshot.margin_utilization_pct > self.manager.config.warning_utilization_pct:
            logger.warning(
                "MarginGate warning: utilization=%.1f%% on %s (free=%d cents)",
                snapshot.margin_utilization_pct * 100,
                signal.contract_id,
                snapshot.free_margin_cents,
            )

        return MarginGateResult(
            approved=True,
            signal=signal,
            utilization_pct=snapshot.margin_utilization_pct,
            free_margin_cents=snapshot.free_margin_cents,
            distance_to_liquidation_pct=snapshot.distance_to_liquidation_pct,
            snapshot=snapshot,
        )

    @staticmethod
    def _is_closing(signal: Signal, positions: list[Position]) -> bool:
        """Detect whether this signal closes / reduces an existing position
        on the same contract id."""
        existing = next((p for p in positions if p.contract_id == signal.contract_id), None)
        if existing is None:
            return False
        signal_side = getattr(signal, "side", None)
        if signal_side is None:
            return False
        # Opposite-side same-contract = reducing.
        opposite: dict[Side, Side] = {
            Side.BUY: Side.SELL,
            Side.SELL: Side.BUY,
            Side.YES: Side.NO,
            Side.NO: Side.YES,
        }
        # Wrap in bool() — ``getattr`` typed as Any so the equality
        # would otherwise propagate Any out of a bool-typed function.
        return bool(signal_side == opposite.get(existing.side))
