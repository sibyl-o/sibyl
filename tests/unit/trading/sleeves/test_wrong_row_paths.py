"""Four more paths that record a claim the producer cannot justify.

7-leg panel review of the `unknown` change, 2026-08-18. The change fixed the
final verdict branch; the panel found the same defect class in the branches
AROUND it, which I had not looked at because I was reviewing my own diff rather
than the function.

Every one below is CONFIRMED by probe against source, not accepted on the
panel's say-so — and one was nearly rejected because my first probe drove the
wrong branch (see C5). Claims the panel made that did NOT reproduce are
recorded in the PR discussion, not here.

  C1  non-terminal status + ONE leg filled  -> `failed`   (4 legs flagged)
  C2  broker says `filled`, legs absent     -> `failed`   (4 legs flagged)
  C3  poll returns a LIST, not a dict       -> CRASH, NO SESSION ROW (2 legs)
  C5  adapter KeyError during recovery      -> `failed`   (1 leg, Kimi)

C1 and C2 are the previous commit's bug repeated one branch earlier. C3 breaks
the invariant `test_EVERY_exit_path_writes_a_session_row` is named for — the
one thing this module is supposed to guarantee. C5 launders an adapter parsing
bug into an object-level claim about the book.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.markets.base import Side
from sibyl.trading.sleeves.producer import load_sessions
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


def _legs(a: str, b: str) -> list[dict]:
    return [
        {
            "symbol": SPREAD[0]["symbol"],
            "side": "sell",
            "ratio_qty": "1",
            "filled_qty": a,
            "filled_avg_price": "3.14",
        },
        {
            "symbol": SPREAD[1]["symbol"],
            "side": "buy",
            "ratio_qty": "1",
            "filled_qty": b,
            "filled_avg_price": "2.62",
        },
    ]


class _Ord:
    exchange_order_id = "srv-1"
    order_id = "srv-1"


class Scripted:
    """Submit OK; each poll yields the next item (an Exception is raised)."""

    def __init__(self, seq, *, rec=None, rec_exc=None, order=_Ord):
        self.seq, self.rec, self.rec_exc, self.n = seq, rec, rec_exc, 0
        self._order = order

    async def place_multileg_options_order(self, **kw):
        return self._order()

    async def get_order_raw(self, oid):
        item = self.seq[min(self.n, len(self.seq) - 1)]
        self.n += 1
        if isinstance(item, Exception):
            raise item
        return item

    async def get_order_by_client_id(self, cid):
        if self.rec_exc:
            raise self.rec_exc
        if self.rec is None:
            raise ConnectionError("unreachable")
        return self.rec


async def _rule(**_):
    return TradePlan(
        legs=SPREAD,
        qty=1,
        net_price_cents=-52,
        side=Side.SELL,
        max_loss_cents=44_800,
        underlying="SPY",
    )


def _run(tmp_path: Path, broker, **kw):
    return asyncio.run(
        run_session(
            arm="a",
            rule=_rule,
            broker=broker,
            now=datetime(2026, 8, 18, 15, 0, tzinfo=UTC),
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
            max_polls=2,
            **kw,
        )
    )


# --- C1: a partial fill on a LIVE order is not "did not fill" ----------------


def test_a_partial_fill_on_a_NON_TERMINAL_order_is_UNKNOWN(tmp_path: Path) -> None:
    """`if partial: return _failed(...)` fires BEFORE the terminal check, so a
    working order with one leg filled asserts "did not fill" while the second
    leg can still fill before the close (time_in_force=day)."""
    broker = Scripted([{"id": "srv-1", "status": "new", "qty": "1", "legs": _legs("1", "0")}])
    out = _run(tmp_path, broker)
    assert out.status == "unknown", out.reason
    assert not out.green
    assert "did not fill" not in out.reason


def test_a_partial_fill_on_a_TERMINAL_order_is_still_FAILED(tmp_path: Path) -> None:
    """The control. Once the broker says canceled/expired, the legs that filled
    are a FACT and the structure is genuinely not the one assessed. Widening C1
    must not swallow this — a naked short must never read as merely unknown."""
    for bad in ("canceled", "expired", "rejected"):
        d = tmp_path / bad
        d.mkdir()
        broker = Scripted([{"id": "srv-1", "status": bad, "qty": "1", "legs": _legs("1", "0")}])
        out = _run(d, broker)
        assert out.status == "failed", f"{bad}: {out.reason}"
        assert "PARTIALLY filled" in out.reason


# --- C2: the broker's own `filled` must not be overridden into `failed` ------


def test_a_FILLED_order_with_no_leg_evidence_is_UNKNOWN_not_failed(tmp_path: Path) -> None:
    """Produced the self-contradicting row `did not fill: terminal status filled`.

    Missing leg detail is missing EVIDENCE, not proof of no fill. Overriding
    the broker's own terminal answer with our failure to parse it is the same
    inversion as treating a lost submit response as proof of no order.
    """
    broker = Scripted([{"id": "srv-1", "status": "filled", "qty": "1"}])
    out = _run(tmp_path, broker)
    assert out.status == "unknown", out.reason
    assert not out.green
    assert "did not fill" not in out.reason


def test_a_FILLED_order_with_ALL_legs_filled_is_still_GREEN(tmp_path: Path) -> None:
    """The control for C2: real fills must still produce the one green row the
    whole campaign is waiting on."""
    broker = Scripted([{"id": "srv-1", "status": "filled", "qty": "1", "legs": _legs("1", "1")}])
    out = _run(tmp_path, broker)
    assert out.status == "filled" and out.green, out.reason


# --- C3: a malformed poll response must not destroy the session row ----------


class _ListReturningPoll:
    """An Order with no usable id makes poll_id "", and `GET /v2/orders/` on
    Alpaca returns a LIST of orders rather than one order."""

    class _NoId:
        exchange_order_id = ""
        order_id = ""

    async def place_multileg_options_order(self, **kw):
        return self._NoId()

    async def get_order_raw(self, oid):
        return [{"id": "someone-elses-order", "status": "filled"}]

    async def get_order_by_client_id(self, cid):
        raise ConnectionError("unreachable")


def test_a_NON_DICT_poll_response_still_writes_a_session_row(tmp_path: Path) -> None:
    """`payload.get(...)` sits OUTSIDE the poll's try, so a list response threw
    AttributeError straight out of run_session: no session row, no trade log,
    and a live order nobody records. That breaks the single invariant this
    module guarantees — every exit path writes exactly one row."""
    out = _run(tmp_path, _ListReturningPoll())
    assert out.status == "unknown", out.reason
    assert not out.green
    assert len(load_sessions(tmp_path / "s.jsonl")) == 1


def test_a_LIST_response_is_never_read_as_someone_elses_FILL(tmp_path: Path) -> None:
    """The dangerous half of C3: the list contains a FILLED order belonging to
    someone else. Nothing may harvest a status from a response that is not our
    order's."""
    out = _run(tmp_path, _ListReturningPoll())
    assert out.status != "filled"
    assert not out.green


# --- C5: an adapter's own bug is not the broker answering --------------------


class _SubmitRaisesRecoveryBuggy:
    """Submit raises (the real read-timeout case) and the adapter then has an
    INTERNAL parsing bug — `data["id"]` against an unexpected response shape."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def place_multileg_options_order(self, **kw):
        raise TimeoutError("read timeout — response lost, order may be live")

    async def get_order_raw(self, oid):
        raise AssertionError("not reached")

    async def get_order_by_client_id(self, cid):
        raise self.exc


@pytest.mark.parametrize("exc", [KeyError("id"), IndexError("list index out of range")])
def test_an_adapter_PARSING_bug_is_not_the_broker_answering(tmp_path: Path, exc) -> None:
    """`KeyError`/`IndexError` are `LookupError` subclasses, so the old default
    `not_found_exceptions=(LookupError,)` read our own parsing bug as the broker
    saying "no such order" and recorded `failed` — an object-level claim about
    the book, sourced from a bug in the code making the claim.

    The default is now EMPTY: nothing counts as a confirmed absence unless the
    caller names the vendor's exact type. Undeclared means unreachable, because
    not-knowing must never be silently promoted to a fact.
    """
    out = _run(tmp_path, _SubmitRaisesRecoveryBuggy(exc))
    assert out.status == "unknown", out.reason
    assert not out.green


def test_a_DECLARED_not_found_type_still_yields_FAILED(tmp_path: Path) -> None:
    """The control for C5: an explicitly declared vendor absence is still a
    fact, and still justifies `failed`. Tightening the default must not break
    the distinction the previous commit was written to create."""

    class VendorNotFound(Exception):
        pass

    out = _run(
        tmp_path,
        _SubmitRaisesRecoveryBuggy(VendorNotFound("404 no such order")),
        not_found_exceptions=(VendorNotFound,),
    )
    assert out.status == "failed", out.reason
    assert not out.green


def test_an_UNDECLARED_LookupError_no_longer_silently_means_not_found(tmp_path: Path) -> None:
    """Pins the default change itself. Before, a bare LookupError from anywhere
    inside the adapter meant `failed`; now it means `unknown` unless declared."""
    out = _run(tmp_path, _SubmitRaisesRecoveryBuggy(LookupError("404")))
    assert out.status == "unknown", out.reason
    out2 = _run(
        tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path,
        _SubmitRaisesRecoveryBuggy(LookupError("404")),
        not_found_exceptions=(LookupError,),
    )
    assert out2.status == "failed", out2.reason
