"""Never assert `failed` for a state the producer cannot justify.

7-leg panel, 2026-08-17, unanimous against the framing I brought it. I proposed
recording `failed` (honest about the gate) plus an alert (honest about the
exposure). Zero of seven agreed. The objection, in Kimi's words, uses this
module's own design rule against it:

    "The closed vocabulary exists so a crash can't borrow a legitimate no-trade
    code. The same rule must stop a maybe-live-position from borrowing a
    definitely-flat code."

`failed` is an OBJECT-LEVEL claim — "the order did not fill". When all the
producer has is a META-LEVEL fact — "I do not know what happened" — asserting
`failed` is false. Grok: *"When all you have is a meta-level fact ... that is
what the row must say."* And on why gate-conservatism does not rescue it:
*"That argument licenses every lie that happens to be pessimistic.
Conservatism-for-the-gate is the lens that produced 40 days of phantom flats."*

TWO THINGS CHANGE HERE, both narrow, deliberately leaving cancel / pre-trade
interlock / end-of-day reconciler for a designed change rather than widening
the order path the night before the first counted session:

1. A recovered order is POLLED TO TERMINAL rather than trusted as-is. Measured
   before this change: a recovered `accepted`/`new`/`pending_new`/
   `partially_filled` order recorded `failed` and wrote nothing, so it could
   fill later untracked. The orphan had been moved, not closed.

2. A THIRD status, `unknown`, for what cannot be justified: a still-working
   order after polling, or a broker that could not be reached. It is non-green
   by construction (`green` already returns False for any status other than
   `filled`/`no_trade`), so the gate is unchanged and no streak can be built on
   not-knowing.

`failed` keeps its meaning and its justification: the broker ANSWERED, and the
answer was no.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Side
from sibyl.trading.sleeves.producer import SessionOutcome, _is_verified_fill
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


def _legs(filled: str = "1", price: str | None = "3.14") -> list[dict]:
    return [
        {
            "symbol": "SPY260911P00752000",
            "side": "sell",
            "ratio_qty": "1",
            "filled_qty": filled,
            "filled_avg_price": price,
        },
        {
            "symbol": "SPY260911P00747000",
            "side": "buy",
            "ratio_qty": "1",
            "filled_qty": filled,
            "filled_avg_price": "2.62" if price else None,
        },
    ]


class Broker:
    """Submit raises; recovery answers with whatever ``sequence`` dictates."""

    def __init__(self, *, sequence: list[dict] | None = None, recover_exc: Exception | None = None):
        self.sequence = sequence or []
        self.recover_exc = recover_exc
        self.recover_calls = 0
        self.polls = 0

    async def place_multileg_options_order(self, **kw):
        raise TimeoutError("read timeout — response lost")

    async def get_order_raw(self, order_id: str) -> dict:
        self.polls += 1
        i = min(self.polls, len(self.sequence) - 1)
        return self.sequence[i]

    async def get_order_by_client_id(self, cid: str) -> dict:
        self.recover_calls += 1
        if self.recover_exc is not None:
            raise self.recover_exc
        return self.sequence[0]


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
            now=datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
            max_polls=3,
            **kw,
        )
    )


# --- 1. a recovered order is POLLED, not trusted -----------------------------


def test_a_recovered_WORKING_order_is_polled_to_terminal(tmp_path: Path) -> None:
    """It settles while we watch, so the session is a normal green fill."""
    broker = Broker(
        sequence=[
            {"id": "srv-1", "status": "accepted", "qty": "1", "legs": _legs("0", None)},
            {"id": "srv-1", "status": "filled", "qty": "1", "legs": _legs()},
        ]
    )
    out = _run(tmp_path, broker)
    assert broker.polls > 0, "a recovered non-terminal order must be POLLED"
    assert out.status == "filled" and out.green, out.reason


def test_the_recovered_then_filled_order_reaches_the_trade_log(tmp_path: Path) -> None:
    broker = Broker(
        sequence=[
            {"id": "srv-1", "status": "accepted", "qty": "1", "legs": _legs("0", None)},
            {"id": "srv-1", "status": "filled", "qty": "1", "legs": _legs()},
        ]
    )
    _run(tmp_path, broker)
    rows = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert len(rows) == 1
    assert [leg["fill_price_cents"] for leg in rows[0]["legs"]] == [314, 262]


# --- 2. what cannot be justified is UNKNOWN, not failed ----------------------


def test_a_STILL_WORKING_order_after_polling_is_UNKNOWN_not_failed(tmp_path: Path) -> None:
    """The measured defect. A live order that never settles inside the poll
    budget is not "did not fill" — the producer does not know what it did, and
    the order can fill after the process exits."""
    broker = Broker(
        sequence=[{"id": "srv-1", "status": "accepted", "qty": "1", "legs": _legs("0", None)}]
    )
    out = _run(tmp_path, broker)
    assert out.status == "unknown", out.reason
    assert not out.green, "not knowing must never build a streak"
    assert "srv-1" in out.reason, "the row must name the order a human has to reconcile"


def test_an_UNREACHABLE_broker_is_UNKNOWN_not_failed(tmp_path: Path) -> None:
    """ "No such order" and "I could not ask" were indistinguishable; both became
    `failed`. Only the first is justified."""
    out = _run(tmp_path, Broker(recover_exc=ConnectionError("network is down")))
    assert out.status == "unknown"
    assert not out.green
    assert "unreachable" in out.reason.lower()
    assert "may be live and unrecorded" in out.reason, (
        "the row must say what the producer does not know, not assert a flat book"
    )


def test_a_broker_that_ANSWERS_no_such_order_is_still_FAILED(tmp_path: Path) -> None:
    """`failed` keeps its meaning: the broker answered, and the answer was no.
    Widening `unknown` to cover this would throw away a fact we actually have."""
    # Declares LookupError EXPLICITLY. It used to be the default, until panel
    # review showed the default swallowed KeyError/IndexError (both LookupError
    # subclasses) and read an adapter parsing bug as the broker answering.
    out = _run(
        tmp_path,
        Broker(recover_exc=LookupError("404 no such order")),
        not_found_exceptions=(LookupError,),
    )
    assert out.status == "failed"
    assert not out.green


def test_UNKNOWN_is_non_green_by_construction() -> None:
    """No change to the `green` property was needed — it already refuses any
    status outside {filled, no_trade}. Pinned so a later edit cannot make
    not-knowing green."""
    o = SessionOutcome(session_date="2026-08-17", arm="a", status="unknown", reason="x")
    assert not o.green
    assert "unknown" in o.explain.lower() or "NOT green" in o.explain


def test_UNKNOWN_can_never_satisfy_the_registration_gate() -> None:
    o = SessionOutcome(
        session_date="2026-08-17",
        arm="a",
        status="unknown",
        reason="live order srv-1",
        exchange_order_id="srv-1",
        filled_qty=1,
        max_loss_cents=44_800,
    )
    assert not _is_verified_fill(o, sleeve_base_cents=1_000_000), (
        "an unknown carrying fill-shaped fields must still not count as a verified fill"
    )


# --- 2b. the hole the FIRST version of this fix left open --------------------
#
# Found by probing the fix rather than by reading it. The first version guarded
# the unknown branch with `if status and status not in (...)`, so an EMPTY
# status fell through to `failed`. Empty is not a benign default here — it is
# what the poll loop leaves behind when every single poll RAISED, which is the
# producer having learned nothing at all.
#
# And it is the WORST case, not a marginal one: in all of these the submit
# SUCCEEDED. An order is definitely live. The old code then recorded "did not
# fill" — a stronger false claim than any of the cases the fix was written for,
# left open by the fix itself.


class _SubmitOkThenBlind:
    """Submit SUCCEEDS, then the network dies. Nothing is ever learned."""

    class _Order:
        exchange_order_id = "srv-9"
        order_id = "srv-9"

    def __init__(self, *, recover_exc: Exception) -> None:
        self.recover_exc = recover_exc

    async def place_multileg_options_order(self, **kw):
        return self._Order()

    async def get_order_raw(self, order_id: str) -> dict:
        raise ConnectionError("network down mid-poll")

    async def get_order_by_client_id(self, cid: str) -> dict:
        raise self.recover_exc


def test_a_LIVE_order_we_lost_contact_with_is_UNKNOWN(tmp_path: Path) -> None:
    """The submit returned an order id. Then every poll raised and recovery was
    unreachable. `failed` here asserts a flat book about an order we KNOW was
    accepted — the strongest false claim the module can make."""
    out = _run(tmp_path, _SubmitOkThenBlind(recover_exc=ConnectionError("down")))
    assert out.status == "unknown", out.reason
    assert not out.green


def test_a_LIVE_order_with_NO_recovery_port_is_UNKNOWN(tmp_path: Path) -> None:
    """Absence of the optional hook is absence of information, not evidence.

    The port is genuinely absent here — declared as a class that never defines
    the method. (`del` on the instance would not have removed it: the method
    lives on the class, and `getattr(broker, ...)` would still have found it.
    My first version of this test did exactly that and raised AttributeError
    instead of testing anything.)
    """

    class LiveOrderNoRecoveryPort:
        class _Order:
            exchange_order_id = "srv-9"
            order_id = "srv-9"

        async def place_multileg_options_order(self, **kw):
            return self._Order()

        async def get_order_raw(self, order_id: str) -> dict:
            raise ConnectionError("network down mid-poll")

    broker = LiveOrderNoRecoveryPort()
    assert not hasattr(broker, "get_order_by_client_id"), "the port must really be absent"
    out = _run(tmp_path, broker)
    assert out.status == "unknown", out.reason
    assert not out.green


def test_a_broker_answering_with_NO_status_field_is_UNKNOWN(tmp_path: Path) -> None:
    """A malformed vendor response is missing data, not evidence of no fill."""

    class NoStatus:
        class _Order:
            exchange_order_id = "srv-9"
            order_id = "srv-9"

        async def place_multileg_options_order(self, **kw):
            return self._Order()

        async def get_order_raw(self, order_id: str) -> dict:
            return {"id": "srv-9", "legs": []}

        async def get_order_by_client_id(self, cid: str) -> dict:
            return {"id": "srv-9", "legs": []}

    out = _run(tmp_path, NoStatus())
    assert out.status == "unknown", out.reason
    assert not out.green


def test_the_UNKNOWN_reason_says_UNKNOWN_when_no_status_was_ever_seen(tmp_path: Path) -> None:
    """A row a human has to act on must read as not-knowing, not as a status
    literally named "" — the reason is the only thing the operator sees."""
    out = _run(tmp_path, _SubmitOkThenBlind(recover_exc=ConnectionError("down")))
    assert "srv-9" in out.reason, "must name the order to reconcile"
    assert "did not fill" not in out.reason, (
        "an unknown row must not contain the claim the status is unable to support"
    )


def test_a_TERMINAL_BAD_status_is_still_FAILED_not_swept_into_unknown(tmp_path: Path) -> None:
    """Widening the branch must not swallow the cases where the broker DID
    answer. rejected/canceled/expired are facts and stay `failed`."""
    for bad in ("rejected", "canceled", "expired"):
        d = tmp_path / bad
        d.mkdir()
        broker = Broker(
            sequence=[{"id": "srv-1", "status": bad, "qty": "1", "legs": _legs("0", None)}]
        )
        out = _run(d, broker)
        assert out.status == "failed", f"{bad} is a fact the broker stated: {out.reason}"
        assert not out.green


# --- 3. what did NOT change --------------------------------------------------


def test_a_genuinely_unplaced_order_still_writes_no_trade_log(tmp_path: Path) -> None:
    out = _run(
        tmp_path, Broker(recover_exc=LookupError("404")), not_found_exceptions=(LookupError,)
    )
    assert out.status == "failed"
    assert not (tmp_path / "t.jsonl").exists() or not (tmp_path / "t.jsonl").read_text().strip()


def test_a_recovered_REJECTED_order_stays_failed(tmp_path: Path) -> None:
    """Terminal and negative is a fact, not an unknown."""
    broker = Broker(
        sequence=[{"id": "srv-1", "status": "rejected", "qty": "1", "legs": _legs("0", None)}]
    )
    out = _run(tmp_path, broker)
    assert out.status == "failed"
    assert not out.green


def test_every_path_still_records_exactly_one_session_row(tmp_path: Path) -> None:
    """The invariant this module was built on, re-checked with a third status."""
    from sibyl.trading.sleeves.producer import load_sessions

    cases = [
        Broker(sequence=[{"id": "s", "status": "accepted", "qty": "1", "legs": _legs("0", None)}]),
        Broker(recover_exc=ConnectionError("down")),
        Broker(recover_exc=LookupError("404")),
        Broker(sequence=[{"id": "s", "status": "filled", "qty": "1", "legs": _legs()}]),
    ]
    for i, b in enumerate(cases):
        d = tmp_path / f"case{i}"
        d.mkdir()
        _run(d, b, not_found_exceptions=(LookupError,))
        assert len(load_sessions(d / "s.jsonl")) == 1
