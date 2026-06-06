"""Atomic calendar-roll executor (WS-FLY FLY-3).

Converts a ``RollScheduler`` ``RollSignal`` into two paired ``Signal``s — close
the near-month leg, open the far-month leg — and submits them with one-shot
atomic semantics:

  * close the near leg first;
  * open the far leg **only if** the close was accepted;
  * if the close is rejected, the far leg is never sent;
  * if the far leg fails *after* the close, the position is left flat on the
    near (the safe state — no naked far) and the failure is logged.

Roll orders are **structural** (a contract migration, not a discretionary
trade), so each leg carries ``metadata['execution_style']='roll'`` for the risk
layer to pass it through, and ``metadata['pair_id']`` so fills correlate.
``contract_id`` is built ``family_root + contract_month`` (the convention
``TSMOMStrategy`` emits and the parser now recognizes), since ``RollSignal``
carries the root and the instruments carry the month code.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sibyl.markets.base import Side
from sibyl.markets.roll_scheduler import RollSignal
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)

# contract_id → current mark/mid price in cents (None if unavailable).
PriceResolver = Callable[[str], int | None]


def _contract_id(family_root: str, instrument: Any) -> str:
    """``family_root + contract_month`` → e.g. ``ES`` + ``M26`` → ``ESM26``."""
    return f"{family_root}{instrument.contract_month}"


def _side_for(signed_qty: int) -> Side:
    """Signed roll quantity → side. Negative = SELL, positive = BUY."""
    return Side.SELL if signed_qty < 0 else Side.BUY


def _roll_signal(
    contract_id: str, signed_qty: int, *, price_cents: int, pair_id: str, leg: str, reason: str
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=_side_for(signed_qty),
        quantity=abs(signed_qty),
        price_cents=price_cents,
        edge_cents=0,
        model_prob=0.5,
        confidence=1.0,
        strategy="roll",
        domain="futures",
        metadata={
            "pair_id": pair_id,
            "execution_style": "roll",  # risk layer passes structural rolls through
            "roll_leg": leg,
            "reason": reason,
        },
    )


def roll_to_signals(
    roll: RollSignal, *, price_resolver: PriceResolver
) -> tuple[Signal | None, Signal | None]:
    """``RollSignal`` → (close-near Signal, open-far Signal). Pure + testable.

    Returns ``None`` for a leg whose price can't be resolved — the executor must
    not submit a zero-price structural order. ``near_quantity`` is
    close-direction-inverted (negative = close-from-long → SELL); ``far_quantity``
    opens in the originally-held direction.
    """
    near_cid = _contract_id(roll.family_root, roll.near_instrument)
    far_cid = _contract_id(roll.family_root, roll.far_instrument)
    reason = getattr(roll, "reason", "calendar_roll")

    near_px = price_resolver(near_cid)
    far_px = price_resolver(far_cid)
    close = (
        _roll_signal(
            near_cid,
            roll.near_quantity,
            price_cents=near_px,
            pair_id=roll.pair_id,
            leg="close_near",
            reason=reason,
        )
        if near_px is not None
        else None
    )
    far = (
        _roll_signal(
            far_cid,
            roll.far_quantity,
            price_cents=far_px,
            pair_id=roll.pair_id,
            leg="open_far",
            reason=reason,
        )
        if far_px is not None
        else None
    )
    return close, far


def _accepted(order: Any) -> bool:
    """An order counts as accepted unless it's in a terminal-reject state."""
    if order is None:
        return False
    status = getattr(order, "status", None)
    sval = str(getattr(status, "value", status) or "")
    return sval.lower() not in {"rejected", "cancelled", "canceled", "error"}


class PairedExecutor:
    """Submits calendar-roll legs atomically through a ``TradeExecutor``."""

    def __init__(self, executor: Any, *, price_resolver: PriceResolver) -> None:
        self._executor = executor
        self._price_resolver = price_resolver

    async def execute_roll(self, roll: RollSignal) -> tuple[Any | None, Any | None]:
        close_sig, open_sig = roll_to_signals(roll, price_resolver=self._price_resolver)
        if close_sig is None or open_sig is None:
            logger.warning(
                "roll %s: skipped — could not resolve a leg price (near=%s far=%s)",
                roll.pair_id,
                close_sig is not None,
                open_sig is not None,
            )
            return None, None

        try:
            close_order = await self._executor.submit_signal(close_sig)
        except Exception:  # noqa: BLE001 — never crash the cycle on a roll
            logger.warning(
                "roll %s: close-near submit failed; far not sent", roll.pair_id, exc_info=True
            )
            return None, None
        if not _accepted(close_order):
            logger.warning("roll %s: close-near not accepted; far skipped", roll.pair_id)
            return close_order, None

        try:
            open_order = await self._executor.submit_signal(open_sig)
        except Exception:  # noqa: BLE001
            logger.warning(
                "roll %s: open-far failed after close; near left flat (safe)",
                roll.pair_id,
                exc_info=True,
            )
            return close_order, None
        logger.info(
            "roll %s: close %s + open %s submitted",
            roll.pair_id,
            close_sig.contract_id,
            open_sig.contract_id,
        )
        return close_order, open_order

    async def execute_rolls(self, rolls: list[RollSignal]) -> list[tuple[Any | None, Any | None]]:
        return [await self.execute_roll(r) for r in rolls]
