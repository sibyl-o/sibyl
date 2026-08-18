"""A submit that RAISES is not proof the order was never placed.

Found by the 2026-08-17 fake-vs-real audit, in code written the same day, and
confirmed against source. `_recover_by_client_id` was added for the POLL
failure path and never wired to the SUBMIT failure path — so the exact state it
exists to prevent is still reachable one line earlier.

THE SEQUENCE, all of it verified in-repo:

  1. POST /v2/orders is delivered; the broker places the order.
  2. The response is lost (`httpx.ReadTimeout`). `AlpacaClient._request` retries
     the identical body up to MAX_RETRIES=3 (`client.py:73`, retry on
     `TimeoutException`). POST is not idempotent, but `client_order_id` is on
     the wire (`client.py:1099`).
  3. Alpaca rejects the retry: "client_order_id must be unique" — measured live
     2026-08-17.
  4. That exception reaches `run_session`'s submit `except`, which returns
     `_failed(...)` WITHOUT attempting recovery.
  5. `_already_produced` gates on a GREEN row and the client id is the stable
     `f"{arm}-{session_date}"`, so every same-day retry 422s too. Permanent for
     that session.

Result: a filled spread with no trade-log entry, no ledger booking, and no NAV
impact — which `session_runner`'s own docstring calls "strictly worse than a
missed session". The fix is the one already written for the poll path: never
conclude "not placed" without asking by the id we control.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Side
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


def _filled_payload() -> dict:
    return {
        "id": "srv-77",
        "status": "filled",
        "qty": "1",
        "filled_avg_price": "-0.52",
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
                "filled_qty": "1",
                "filled_avg_price": "2.62",
            },
        ],
    }


class DeliveredThenLost:
    """The real failure: the broker HAS the order; the caller saw an exception.

    Models what `_request`'s retry-on-timeout actually produces — the order is
    recorded broker-side BEFORE the exception surfaces, which is the ordering
    every hand-written fake in this repo gets backwards (they raise before
    recording, so a submit exception really does mean nothing was placed).
    """

    def __init__(self, *, exc: Exception | None = None):
        self.exc = exc or RuntimeError("client_order_id must be unique")
        self.orders: dict[str, dict] = {}

    async def place_multileg_options_order(self, *, legs, qty, net_price_cents, side, order_id=""):
        self.orders[order_id] = _filled_payload()  # delivered and FILLED...
        raise self.exc  # ...and then the response is lost

    async def get_order_raw(self, order_id: str) -> dict:
        raise AssertionError("must not be reached — there is no exchange id to poll")

    async def get_order_by_client_id(self, client_order_id: str) -> dict:
        if client_order_id not in self.orders:
            raise LookupError("no such client_order_id")
        return self.orders[client_order_id]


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
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
            max_polls=2,
            # This file's fakes signal "no such order" with LookupError. That was
            # once the default; panel review removed it, because KeyError and
            # IndexError are LookupError subclasses and an adapter's own parsing
            # bug was being read as the broker answering. Declared explicitly now
            # — which is the point: a confirmed absence must be NAMED.
            not_found_exceptions=(LookupError,),
        )
    )


def test_a_submit_exception_does_NOT_orphan_an_order_the_broker_accepted(
    tmp_path: Path,
) -> None:
    """The headline. The broker filled it; the caller only saw an exception."""
    out = _run(tmp_path, DeliveredThenLost())
    assert out.status == "filled", out.reason
    assert out.green
    assert out.exchange_order_id == "srv-77"


def test_the_recovered_submit_reaches_the_TRADE_LOG(tmp_path: Path) -> None:
    """Recovery is only real if the ledger can see the position."""
    _run(tmp_path, DeliveredThenLost())
    rows = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert len(rows) == 1
    assert [leg["fill_price_cents"] for leg in rows[0]["legs"]] == [314, 262]


def test_a_TIMEOUT_on_submit_is_recovered_too(tmp_path: Path) -> None:
    """The originating case: `_request` retries on TimeoutException, so the
    caller can see a timeout for an order that was delivered."""
    out = _run(tmp_path, DeliveredThenLost(exc=TimeoutError("read timeout")))
    assert out.green and out.status == "filled"


def test_a_GENUINELY_unplaced_order_still_fails(tmp_path: Path) -> None:
    """Recovery must not manufacture a fill. If the broker has no record of the
    client id, the submit really did fail."""

    class NeverDelivered(DeliveredThenLost):
        async def place_multileg_options_order(self, **kw):
            raise RuntimeError("connection refused before the request left")

    out = _run(tmp_path, NeverDelivered())
    assert out.status == "failed"
    assert not out.green
    assert not (tmp_path / "t.jsonl").exists() or not (tmp_path / "t.jsonl").read_text().strip()


def test_a_recovered_order_that_was_REJECTED_stays_failed(tmp_path: Path) -> None:
    """Recovery answers "what happened", never "please say it filled"."""

    class Rejected(DeliveredThenLost):
        async def get_order_by_client_id(self, client_order_id: str) -> dict:
            p = _filled_payload()
            p["status"] = "rejected"
            for leg in p["legs"]:
                leg["filled_qty"] = "0"
                leg["filled_avg_price"] = None
            return p

    out = _run(tmp_path, Rejected())
    assert out.status == "failed"
    assert not out.green


def test_a_broker_without_recovery_reports_UNKNOWN_not_failed(tmp_path: Path) -> None:
    """The hook stays optional, but its ABSENCE is not evidence of a flat book.

    CORRECTED 2026-08-17: this asserted `failed`. A port that cannot ask the
    broker anything has zero information, and `failed` asserted a fact it did
    not have. Non-green either way, so the gate is unchanged — and it puts the
    pressure where it belongs, on implementing the recovery hook.
    """

    class NoRecovery:
        async def place_multileg_options_order(self, **kw):
            raise RuntimeError("boom")

        async def get_order_raw(self, order_id: str) -> dict:
            raise AssertionError("unreachable")

    out = _run(tmp_path, NoRecovery())
    assert out.status == "unknown"
    assert not out.green


def test_the_fake_ORDERING_is_what_made_this_invisible(tmp_path: Path) -> None:
    """Pins the audit's actual lesson, so it cannot quietly regress.

    Every hand-written fake in this repo raises BEFORE recording the order, so
    a submit exception genuinely means nothing was placed — and the suite could
    only ever confirm that belief. `DeliveredThenLost` records FIRST and raises
    SECOND, which is the real ordering, and that single change is what makes
    the defect expressible at all.
    """
    b = DeliveredThenLost()
    _run(tmp_path, b)
    assert b.orders, "the broker must hold the order despite the caller seeing an exception"
