"""A partially-filled package must be RECORDED even though it is not green.

TRACED, not guessed (2026-08-17). A credit spread whose short leg fills and
long leg does not leaves a NAKED SHORT PUT — undefined risk — where the
max-loss assertion had approved a $440 defined-risk spread. Two separate things
go wrong, and they need separate fixes:

1. The SESSION must not be green. A partial is not the position the rule
   proposed, and its recorded `max_loss_cents` would be the SPREAD's, which is
   a lie about an unhedged leg. `_is_verified_fill` would otherwise accept it
   and it would count toward registration.

2. The LEDGER must still see it. `run_session` returned `_failed` BEFORE
   `append_trade_log_entry`, so the trade log never learned about a position
   that genuinely exists at the broker. Verified by replaying the entry the
   writer would have produced: the ledger books the filled leg only and holds
   `{'SPY260911P00752000': -1}` — correct about what is held. Without the entry
   the sleeve NAV simply omits a live naked short.

So: the ledger records REALITY, and the gate separately refuses to COUNT it.
Suppressing the record to keep the books tidy is how a real position becomes
invisible, which is strictly worse than a session that reads red.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Order, Side
from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, load_trade_log
from sibyl.trading.sleeves.producer import _is_verified_fill
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


class PartialBroker:
    """Short leg fills, long leg does not — the naked-short case."""

    def __init__(self, order_status: str = "partially_filled"):
        self.order_status = order_status

    async def place_multileg_options_order(self, *, legs, qty, net_price_cents, side, order_id=""):
        return Order(
            # OptionLeg objects, not dicts — session zero found the runner was
            # passing plan dicts straight to a client that wants wire types.
            contract_id="+".join(sorted(leg.symbol for leg in legs)),
            order_id=order_id or "cid-1",
            side=side,
            price_cents=abs(net_price_cents),
            quantity=qty,
            status="new",
            exchange_order_id="srv-1",
        )

    async def get_order_raw(self, order_id: str) -> dict:
        return {
            "id": "srv-1",
            "status": self.order_status,
            "qty": "1",
            "legs": [
                {
                    "symbol": "SPY260911P00752000",
                    "side": "sell",
                    "ratio_qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "3.14",
                },
                {
                    "symbol": "SPY260911P00747000",
                    "side": "buy",
                    "ratio_qty": "1",
                    "filled_qty": "0",
                    "filled_avg_price": None,
                },
            ],
        }


async def _rule(**_):
    return TradePlan(
        legs=SPREAD,
        qty=1,
        net_price_cents=-52,
        side=Side.SELL,
        max_loss_cents=44_800,
        underlying="SPY",
    )


def _run(tmp_path: Path, broker):
    return asyncio.run(
        run_session(
            arm="spy_put_credit_spread",
            rule=_rule,
            broker=broker,
            now=datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "sessions.jsonl",
            trade_log_path=tmp_path / "options_trades.jsonl",
            poll_interval_s=0,
            max_polls=2,
        )
    )


def test_a_partial_fill_is_NOT_a_green_session(tmp_path: Path) -> None:
    """It is not the position the rule proposed, and its planned max loss
    describes a hedge that does not exist."""
    out = _run(tmp_path, PartialBroker())
    assert not out.green
    assert "partial" in out.reason.lower()


def test_a_partial_fill_IS_written_to_the_trade_log(tmp_path: Path) -> None:
    """The bug. The runner returned before appending, so a position that really
    exists at the broker was invisible to the sleeve NAV."""
    _run(tmp_path, PartialBroker())
    rows = [
        json.loads(x)
        for x in (tmp_path / "options_trades.jsonl").read_text().splitlines()
        if x.strip()
    ]
    assert len(rows) == 1, "the filled leg must reach the ledger"
    assert rows[0]["status"] == "partial"
    filled = [leg for leg in rows[0]["legs"] if leg["filled_qty"] > 0]
    assert [leg["symbol"] for leg in filled] == ["SPY260911P00752000"]


def test_the_ledger_then_holds_the_NAKED_leg_and_the_NAV_sees_it(tmp_path: Path) -> None:
    """End to end: the whole point of recording it is that NAV stops lying."""
    _run(tmp_path, PartialBroker())
    entries = list(load_trade_log(tmp_path / "options_trades.jsonl"))
    s = OptionsSleeveLedger().replay(entries)["spy_put_credit_spread"]
    assert s.positions == {"SPY260911P00752000": -1}
    assert s.cash_cents > 0, "the short leg was sold, so cash came in"


def test_the_partial_session_cannot_satisfy_the_registration_gate(tmp_path: Path) -> None:
    """A naked short must never be the fill that unlocks a 30-day window."""
    out = _run(tmp_path, PartialBroker())
    assert not _is_verified_fill(out, sleeve_base_cents=1_000_000)


def test_a_FULLY_unfilled_order_writes_NO_trade_log_entry(tmp_path: Path) -> None:
    """The other side: with nothing filled there is no position, so there must
    be no entry. Recording an empty one would fabricate a trade."""

    class NothingFilled(PartialBroker):
        async def get_order_raw(self, order_id: str) -> dict:
            p = await PartialBroker.get_order_raw(self, order_id)
            p["status"] = "canceled"
            for leg in p["legs"]:
                leg["filled_qty"] = "0"
                leg["filled_avg_price"] = None
            return p

    out = _run(tmp_path, NothingFilled())
    assert not out.green
    assert (
        not (tmp_path / "options_trades.jsonl").exists()
        or not (tmp_path / "options_trades.jsonl").read_text().strip()
    )


def test_a_CANCELLED_order_that_partially_filled_is_still_recorded(tmp_path: Path) -> None:
    """Terminal-but-partial is the likeliest real shape: the venue fills one leg
    then cancels the rest. The position is no less real for the order being
    over."""
    out = _run(tmp_path, PartialBroker(order_status="canceled"))
    assert not out.green
    rows = [
        json.loads(x)
        for x in (tmp_path / "options_trades.jsonl").read_text().splitlines()
        if x.strip()
    ]
    assert len(rows) == 1
