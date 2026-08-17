"""Sleeve producer primitives — the sizing authority, and the smoke trade.

WHY THIS EXISTS
---------------
The ADR-023 Phase-4 producer tier never worked. Measured 2026-08-17: of 11
pre-registered arms, 9 had never placed a single order in the campaign's life,
and the 2 that did (`gamma_scalp`, `butterfly`) destroyed their NAV in 8 days
and were killed. Full post-mortem:
``docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md``.

Two failures produced that outcome, and this module exists to make each one
unrepresentable rather than merely fixed:

1. **The sizing authority was the wrong number.** Orders were sized against the
   SHARED ~$97.8k broker equity instead of the sleeve's $10k measurement base,
   while `max_position_pct = 8.0` parsed as a fraction (800%). The effective
   per-position ceiling was $978,147 on a $97,815 account. ``max_order_notional_cents``
   makes the sleeve base the authority and lets broker equity only REDUCE it.

2. **Nothing refused the order at the last moment.** Config was the only guard,
   and config was wrong. ``assert_max_loss_within_sleeve`` runs in the order
   path, immediately before submit, on a max loss the caller must compute. It
   is deliberately redundant with config validation, because config parsing
   will be wrong again some day and the order path is the last place that can
   say no.

THE SMOKE TRADE
---------------
A producer that is "active" proves nothing — `sibyl-dx-paper` cycled 390 times
placing zero orders while reporting healthy. ``smoke_trade`` is the admission
test: submit one real minimal order, poll it to a terminal state, and return
what actually happened. A producer that cannot complete it is not a producer,
and its sleeve must not accrue measurement rows.

All money is integer cents (`.claude/rules/positions-ledger.md`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Fraction of the sleeve base a SINGLE position may risk. A fraction in (0, 1],
# never a whole percent — the unit confusion that read 8.0 as 800% is the
# reason this constant lives in code with a test rather than in a TOML
# (#1859, lint at scripts/check_risk_pct_units.py).
SIZING_CAP_PCT = 0.10


class SleeveSizingError(RuntimeError):
    """An order that must never reach the broker."""


def max_order_notional_cents(*, sleeve_base_cents: int, broker_equity_cents: int) -> int:
    """Largest notional a single position may take, in integer cents.

    ``min(sleeve_base, broker_equity) * SIZING_CAP_PCT``. The asymmetry is the
    whole point:

    * broker equity ABOVE the base is ignored — a sleeve cannot borrow the
      account's size just because the account is large. That is precisely how a
      $10k sleeve came to hold $39,886 of exposure;
    * broker equity BELOW the base does reduce it — sizing against a base the
      account can no longer fund is fictional in the other direction.

    A non-positive base raises rather than returning 0: a zero cap is
    indistinguishable from a legitimate no-trade decision, and a non-positive
    base is exactly the state that froze `control_1n` for a month.
    """
    if not isinstance(sleeve_base_cents, int) or isinstance(sleeve_base_cents, bool):
        raise SleeveSizingError(f"sleeve base must be integer cents, got {sleeve_base_cents!r}")
    if sleeve_base_cents <= 0:
        raise SleeveSizingError(
            f"non-positive sleeve base ({sleeve_base_cents}c) — refusing to size an order; "
            "returns are undefined on a non-positive base and a 0 cap would look like a no-trade"
        )
    effective = min(sleeve_base_cents, max(0, int(broker_equity_cents)))
    return int(effective * SIZING_CAP_PCT)


def assert_max_loss_within_sleeve(*, max_loss_cents: int, sleeve_base_cents: int) -> None:
    """Refuse, in the order path, any order that can lose more than the cap.

    ``max_loss_cents`` is the caller's COMPUTED worst case for the structure
    (for a long single leg, the premium paid). Deliberately redundant with
    config validation: config was the only guard in 2026-07 and it was wrong,
    so this is the assertion that would still have refused the order.
    """
    if not isinstance(max_loss_cents, int) or isinstance(max_loss_cents, bool):
        raise SleeveSizingError(f"max loss must be integer cents, got {max_loss_cents!r}")
    cap = max_order_notional_cents(
        sleeve_base_cents=sleeve_base_cents, broker_equity_cents=sleeve_base_cents
    )
    if max_loss_cents > cap:
        raise SleeveSizingError(
            f"REFUSED: max loss {max_loss_cents}c exceeds the sleeve cap {cap}c "
            f"({SIZING_CAP_PCT:.0%} of a {sleeve_base_cents}c base). This assertion is the "
            "last line before the broker — see the 2026-07 sizing incident."
        )


@dataclass(frozen=True)
class SmokeResult:
    """What a producer's admission test actually did. Never a bare bool.

    ``ok`` is True only when an order reached a terminal FILLED state. Every
    other field is the evidence, so a failure can be diagnosed without
    re-running it — the ``doctor/probe.py`` convention that a verdict ships the
    values it was derived from.
    """

    ok: bool
    reason: str
    symbol: str = ""
    order_id: str = ""
    submitted_qty: int = 0
    limit_price_cents: int = 0
    max_loss_cents: int = 0
    terminal_status: str = ""
    # The BROKER's id, distinct from the client id in ``order_id``. Polling the
    # wrong one 404s — see the note in ``smoke_trade``.
    exchange_order_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "symbol": self.symbol,
            "order_id": self.order_id,
            "submitted_qty": self.submitted_qty,
            "limit_price_cents": self.limit_price_cents,
            "max_loss_cents": self.max_loss_cents,
            "terminal_status": self.terminal_status,
            "exchange_order_id": self.exchange_order_id,
        }


class _OrderPort(Protocol):
    async def place_options_order(
        self, symbol: str, side: Any, qty: int, limit_price_cents: int, *, order_id: str = ""
    ) -> Any: ...

    async def get_order(self, order_id: str) -> Any: ...


# Terminal broker states. `filled` is the ONLY one that means the producer
# produced; the rest are terminal failures, and a non-terminal state that never
# resolves is a timeout (also a failure). Nothing here may resolve to success
# by default — the whole point is that silence stopped meaning healthy.
_TERMINAL_OK = "filled"
_TERMINAL_BAD = frozenset({"canceled", "cancelled", "rejected", "expired", "done_for_day"})

# One contract. The admission test proves the PATH works; it must never be a
# position large enough to matter to the sleeve it is admitting.
_SMOKE_QTY = 1

# OCC contract multiplier — premium is quoted per share, risked per contract.
_CONTRACT_MULTIPLIER = 100


async def smoke_trade(
    broker: _OrderPort,
    *,
    symbol: str,
    limit_price_cents: int,
    sleeve_base_cents: int,
    max_polls: int = 30,
    poll_interval_s: float = 2.0,
) -> SmokeResult:
    """Submit ONE minimal order and poll it to a terminal state.

    This is a producer's admission test, not a strategy. It answers exactly one
    question — *can this producer actually place an order that fills?* —
    because "the unit is active" demonstrably does not: `sibyl-dx-paper` ran
    390 cycles placing zero orders while reporting healthy.

    A long single leg is used deliberately: its worst case is the premium paid,
    so ``max_loss`` is exact rather than modelled, and the sizing assertion
    below has something real to refuse.

    Never raises on broker trouble — an unreachable broker is a FAILED
    admission, which is a result the caller must record, not an exception that
    aborts a health sweep. It DOES raise ``SleeveSizingError`` before
    submitting, because an oversized order must not reach the broker at all.
    """
    max_loss_cents = int(limit_price_cents) * _SMOKE_QTY * _CONTRACT_MULTIPLIER
    # Before the broker, always. Config was the only guard in 2026-07.
    assert_max_loss_within_sleeve(
        max_loss_cents=max_loss_cents, sleeve_base_cents=sleeve_base_cents
    )

    base = SmokeResult(
        ok=False,
        reason="",
        symbol=symbol,
        submitted_qty=_SMOKE_QTY,
        limit_price_cents=int(limit_price_cents),
        max_loss_cents=max_loss_cents,
    )

    from dataclasses import replace

    try:
        from sibyl.markets.base import Side

        order = await broker.place_options_order(
            symbol, Side.BUY, _SMOKE_QTY, int(limit_price_cents), order_id=""
        )
    except Exception as exc:  # noqa: BLE001 — a failed admission is a RESULT
        logger.warning("smoke trade: submission failed for %s: %s", symbol, exc)
        return replace(base, reason=f"submission failed: {exc}")

    # An Alpaca order has TWO ids and they are not interchangeable:
    # `order_id` here is the CLIENT id (what we sent, or one Alpaca minted for
    # us) and `exchange_order_id` is the broker's own. `/v2/orders/{id}` accepts
    # ONLY the broker's. Polling the client id returns 404, which a live run on
    # 2026-08-17 proved: the order FILLED while this function reported
    # "poll failed: Not found: /v2/orders/9cac5dc5-...". Every unit test passed,
    # because the fake broker returned one id for both fields — a fake that does
    # not model the real API's shape cannot catch a bug about that shape.
    client_order_id = str(getattr(order, "order_id", "") or "")
    poll_id = str(getattr(order, "exchange_order_id", "") or "") or client_order_id
    status = str(getattr(order, "status", "") or "")
    base = replace(
        base,
        order_id=client_order_id,
        exchange_order_id=str(getattr(order, "exchange_order_id", "") or ""),
        terminal_status=status,
    )

    import asyncio as _asyncio

    for _ in range(max_polls):
        low = status.lower()
        if low == _TERMINAL_OK:
            return replace(base, ok=True, reason="filled", terminal_status=low)
        if low in _TERMINAL_BAD:
            return replace(base, reason=f"terminal without a fill: {low}", terminal_status=low)
        if poll_interval_s:
            await _asyncio.sleep(poll_interval_s)
        try:
            order = await broker.get_order(poll_id)
        except Exception as exc:  # noqa: BLE001
            return replace(base, reason=f"poll failed: {exc}", terminal_status=status)
        status = str(getattr(order, "status", "") or "")
        base = replace(base, terminal_status=status.lower())

    return replace(
        base,
        reason=f"timed out after {max_polls} polls still in '{status}' — not a fill",
        terminal_status=status.lower(),
    )
