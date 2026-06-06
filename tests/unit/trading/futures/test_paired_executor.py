"""WS-FLY FLY-3: atomic calendar-roll PairedExecutor."""

from __future__ import annotations

import asyncio
from datetime import date

from sibyl.markets.base import Side
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.markets.roll_scheduler import RollSignal
from sibyl.trading.futures.paired_executor import PairedExecutor, roll_to_signals

_PRICES = {"ESM26": 500_000, "ESU26": 500_500}


def _resolver(prices=None):
    p = _PRICES if prices is None else prices
    return lambda cid: p.get(cid)


def _roll(near_qty: int = -2, far_qty: int = 2) -> RollSignal:
    reg = FuturesContractRegistry()
    return RollSignal(
        pair_id="ES:2026M->2026U",
        family_root="ES",
        near_instrument=reg.resolve("ES", 2026, "M"),
        far_instrument=reg.resolve("ES", 2026, "U"),
        near_quantity=near_qty,
        far_quantity=far_qty,
        target_spread_cents=None,
        reason="expiry_window_es",
        generated_at=date(2026, 6, 5),
    )


class _FakeOrder:
    def __init__(self, status: str = "filled") -> None:
        self.status = status


class _FakeExecutor:
    """submit_signal returns/raises per a scripted behavior list."""

    def __init__(self, behavior: list[str]) -> None:
        self.behavior = list(behavior)
        self.submitted: list = []

    async def submit_signal(self, signal):  # noqa: ANN001
        self.submitted.append(signal)
        b = self.behavior.pop(0) if self.behavior else "ok"
        if b == "raise":
            raise RuntimeError("venue down")
        return _FakeOrder(status="rejected" if b == "reject" else "filled")


class TestRollToSignals:
    def test_close_long_open_long(self) -> None:
        close, far = roll_to_signals(_roll(near_qty=-2, far_qty=2), price_resolver=_resolver())
        assert close is not None and far is not None
        # near_quantity -2 (close-from-long) → SELL the near month
        assert close.contract_id == "ESM26" and close.side == Side.SELL and close.quantity == 2
        # far_quantity +2 (open-in-held-direction) → BUY the far month
        assert far.contract_id == "ESU26" and far.side == Side.BUY and far.quantity == 2
        assert close.price_cents == 500_000 and far.price_cents == 500_500

    def test_legs_tagged_structural_with_pair_id(self) -> None:
        close, far = roll_to_signals(_roll(), price_resolver=_resolver())
        for leg in (close, far):
            assert leg.metadata["execution_style"] == "roll"
            assert leg.metadata["pair_id"] == "ES:2026M->2026U"
            assert leg.strategy == "roll"
        assert close.metadata["roll_leg"] == "close_near"
        assert far.metadata["roll_leg"] == "open_far"

    def test_close_short_open_short(self) -> None:
        # near +2 (close-from-short) → BUY back; far -2 (re-open short) → SELL.
        close, far = roll_to_signals(_roll(near_qty=2, far_qty=-2), price_resolver=_resolver())
        assert close.side == Side.BUY and far.side == Side.SELL

    def test_unpriced_leg_is_none(self) -> None:
        close, far = roll_to_signals(_roll(), price_resolver=_resolver({"ESM26": 500_000}))
        assert close is not None and far is None  # far has no price


class TestExecuteRoll:
    def test_both_legs_submitted_when_priced_and_accepted(self) -> None:
        ex = _FakeExecutor(["ok", "ok"])
        c, f = asyncio.run(PairedExecutor(ex, price_resolver=_resolver()).execute_roll(_roll()))
        assert c is not None and f is not None
        assert len(ex.submitted) == 2

    def test_close_rejected_skips_far(self) -> None:
        ex = _FakeExecutor(["reject"])
        c, f = asyncio.run(PairedExecutor(ex, price_resolver=_resolver()).execute_roll(_roll()))
        assert f is None and len(ex.submitted) == 1  # far never sent

    def test_close_raises_skips_far(self) -> None:
        ex = _FakeExecutor(["raise"])
        c, f = asyncio.run(PairedExecutor(ex, price_resolver=_resolver()).execute_roll(_roll()))
        assert c is None and f is None and len(ex.submitted) == 1

    def test_far_fails_after_close_leaves_near_flat(self) -> None:
        ex = _FakeExecutor(["ok", "raise"])
        c, f = asyncio.run(PairedExecutor(ex, price_resolver=_resolver()).execute_roll(_roll()))
        assert c is not None and f is None  # close stands; near is flat (safe)
        assert len(ex.submitted) == 2

    def test_unpriced_roll_submits_nothing(self) -> None:
        ex = _FakeExecutor(["ok", "ok"])
        c, f = asyncio.run(
            PairedExecutor(ex, price_resolver=_resolver({"ESM26": 500_000})).execute_roll(_roll())
        )
        assert c is None and f is None and ex.submitted == []

    def test_execute_rolls_batch(self) -> None:
        ex = _FakeExecutor(["ok", "ok", "ok", "ok"])
        results = asyncio.run(
            PairedExecutor(ex, price_resolver=_resolver()).execute_rolls([_roll(), _roll()])
        )
        assert len(results) == 2 and len(ex.submitted) == 4
