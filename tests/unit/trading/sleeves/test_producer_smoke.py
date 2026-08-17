"""The producer admission test.

`sibyl-dx-paper` cycled 390 times placing ZERO orders while systemd reported it
active and its heartbeat looked fresh. "The service is running" is not evidence
that a producer produces. `smoke_trade` is the evidence: one real minimal order,
polled to a terminal state, with the outcome returned as data.

The rule this enables: a sleeve whose producer has never completed a smoke trade
must not accrue measurement rows. 9 of 11 arms accrued 29 flat rows each without
ever placing an order — that is what an un-admitted producer looks like.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from sibyl.trading.sleeves.producer import SleeveSizingError, smoke_trade

SLEEVE = 1_000_000


@dataclass
class _Order:
    order_id: str
    status: str


class _Broker:
    """Records what was submitted and replays a scripted status sequence."""

    def __init__(self, statuses: list[str], *, raise_on_place: Exception | None = None):
        self.statuses = list(statuses)
        self.raise_on_place = raise_on_place
        self.submitted: list[dict] = []
        self.polls = 0

    async def place_options_order(self, symbol, side, qty, limit_price_cents, *, order_id=""):
        if self.raise_on_place:
            raise self.raise_on_place
        self.submitted.append(
            {"symbol": symbol, "qty": qty, "limit_price_cents": limit_price_cents}
        )
        return _Order(order_id="oid-1", status=self.statuses[0])

    async def get_order(self, order_id):
        self.polls += 1
        idx = min(self.polls, len(self.statuses) - 1)
        return _Order(order_id=order_id, status=self.statuses[idx])


def _run(broker, **kw):
    return asyncio.run(
        smoke_trade(
            broker,
            symbol=kw.pop("symbol", "AAPL260918C00250000"),
            limit_price_cents=kw.pop("limit_price_cents", 500),
            sleeve_base_cents=kw.pop("sleeve_base_cents", SLEEVE),
            poll_interval_s=0,
            **kw,
        )
    )


def test_a_fill_is_the_only_success() -> None:
    r = _run(_Broker(["new", "filled"]))
    assert r.ok is True
    assert r.terminal_status == "filled"
    assert r.order_id == "oid-1"


@pytest.mark.parametrize("terminal", ["canceled", "rejected", "expired"])
def test_a_non_fill_terminal_state_is_NOT_success(terminal: str) -> None:
    """A rejected order is a producer that did not produce. It must not read as
    healthy just because the submission call returned."""
    r = _run(_Broker(["new", terminal]))
    assert r.ok is False
    assert r.terminal_status == terminal
    assert terminal in r.reason


def test_never_filling_times_out_rather_than_hanging_or_passing() -> None:
    """An order that sits `new` forever is not a fill. Silence must resolve to
    failure, never to success and never to an unbounded wait."""
    r = _run(_Broker(["new"]), max_polls=3)
    assert r.ok is False
    assert "timed out" in r.reason
    assert r.terminal_status == "new"


def test_a_broker_exception_is_captured_not_raised() -> None:
    """The admission test reports; it does not explode the caller. A producer
    that cannot reach its broker has FAILED admission — that is a result."""
    r = _run(_Broker([], raise_on_place=RuntimeError("403 forbidden")))
    assert r.ok is False
    assert "403 forbidden" in r.reason


def test_an_oversized_order_is_refused_BEFORE_submission() -> None:
    """The sizing assertion runs in the order path. Nothing reaches the broker."""
    b = _Broker(["new", "filled"])
    with pytest.raises(SleeveSizingError, match="max loss"):
        _run(b, limit_price_cents=9_000_000)  # far beyond a $10k sleeve's cap
    assert b.submitted == [], "an oversized order was submitted to the broker"


def test_the_submitted_order_is_one_contract_at_the_quoted_limit() -> None:
    """Minimal by construction: the admission test proves the PATH works, and
    must never be a position large enough to matter."""
    b = _Broker(["new", "filled"])
    _run(b, limit_price_cents=345)
    assert b.submitted == [{"symbol": "AAPL260918C00250000", "qty": 1, "limit_price_cents": 345}]


def test_the_result_carries_the_evidence_not_just_a_verdict() -> None:
    """A verdict must ship the values it was derived from, so a failure can be
    diagnosed without re-running it."""
    r = _run(_Broker(["new", "filled"]), limit_price_cents=500)
    d = r.to_dict()
    assert d["symbol"] == "AAPL260918C00250000"
    assert d["submitted_qty"] == 1
    assert d["limit_price_cents"] == 500
    assert d["max_loss_cents"] == 500 * 100  # premium x contract multiplier
