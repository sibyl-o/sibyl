"""A poll that fails must not orphan a position the broker already filled.

MEASURED against the live API on 2026-08-17: Alpaca rejects a re-used
client_order_id with `client_order_id must be unique`. Because
``run_session`` uses a STABLE `f"{arm}-{session_date}"`, that rejection is what
prevents a same-session retry from doubling a live position — good, and not an
accident.

But it exposes a worse state, which is what this file is about:

  submit succeeds -> broker FILLS -> the poll loop times out or errors
  -> we record `failed` -> a retry is REJECTED as a duplicate
  -> recorded `failed` again, permanently

The session is not green, the trade log has no entry, the sleeve ledger books
nothing — and a real position is open. An untracked position is strictly worse
than a missed session: the campaign is measuring a sleeve whose NAV omits a
live spread.

THE FIX: never conclude "did not fill" without asking the broker one more time
by the id we control. The exchange id may be unknown (the submit response could
have been lost), but the client id is ours by construction.

Note the earlier test `test_a_FAILED_session_CAN_be_retried_in_the_same_session`
asserted that a retry DOES place an order. It passed only because the fake did
not model client_order_id uniqueness — the third time in one day that a fake
which did not model the real API hid a real behaviour. The fake here models it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Order, Side
from sibyl.trading.sleeves.producer import load_sessions
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


class DuplicateClientOrderId(RuntimeError):
    """What Alpaca actually returns: 'client_order_id must be unique'."""


def _filled_payload(oid: str, cid: str) -> dict:
    return {
        "id": oid,
        "client_order_id": cid,
        "status": "filled",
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
                "filled_qty": "1",
                "filled_avg_price": "2.62",
            },
        ],
    }


class RealisticBroker:
    """Models the API facts that actually bite: duplicate client ids are
    REJECTED, and an order can fill while the poll path is failing."""

    def __init__(self, *, poll_raises: bool = False):
        self.poll_raises = poll_raises
        self.by_client: dict[str, str] = {}
        self.placed = 0

    async def place_multileg_options_order(self, *, legs, qty, net_price_cents, side, order_id=""):
        if order_id in self.by_client:
            raise DuplicateClientOrderId("client_order_id must be unique")
        self.placed += 1
        oid = f"srv-{self.placed}"
        self.by_client[order_id] = oid  # the broker HAS it, and it fills
        return Order(
            # OptionLeg objects, not dicts — session zero found the runner was
            # passing plan dicts straight to a client that wants wire types.
            contract_id="+".join(sorted(leg.symbol for leg in legs)),
            order_id=order_id,
            side=side,
            price_cents=abs(net_price_cents),
            quantity=qty,
            status="new",
            exchange_order_id=oid,
        )

    async def get_order_raw(self, order_id: str) -> dict:
        if self.poll_raises:
            raise TimeoutError("network blip during polling")
        oid = order_id if order_id.startswith("srv-") else self.by_client.get(order_id, "")
        return _filled_payload(oid, "")

    async def get_order_by_client_id(self, client_order_id: str) -> dict:
        """The recovery path: ask by the id WE control."""
        oid = self.by_client.get(client_order_id)
        if not oid:
            raise LookupError("no such client_order_id")
        return _filled_payload(oid, client_order_id)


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
            arm="spy_put_credit_spread",
            rule=_rule,
            broker=broker,
            now=datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "sessions.jsonl",
            trade_log_path=tmp_path / "options_trades.jsonl",
            poll_interval_s=0,
            max_polls=2,
            # This file's fakes signal "no such order" with LookupError, which
            # used to be the default until panel review found the default also
            # swallowed KeyError/IndexError — an adapter parsing bug read as the
            # broker answering. Callers must now NAME the vendor's type.
            **{"not_found_exceptions": (LookupError,), **kw},
        )
    )


def test_a_fill_discovered_by_the_CLIENT_id_is_recorded_not_lost(tmp_path: Path) -> None:
    """The headline. Every poll raises, but the order DID fill. Concluding
    "did not fill" would leave a live position with no trade-log entry and no
    NAV impact — the sleeve would be measuring a book that omits it."""
    broker = RealisticBroker(poll_raises=True)
    out = _run(tmp_path, broker)
    assert out.status == "filled", out.reason
    assert out.green
    assert out.exchange_order_id == "srv-1"
    assert out.filled_qty == 1


def test_the_recovered_fill_reaches_the_TRADE_LOG_with_per_leg_prices(
    tmp_path: Path,
) -> None:
    """Recovery is only real if the ledger can book it."""
    _run(tmp_path, RealisticBroker(poll_raises=True))
    rows = [
        json.loads(x)
        for x in (tmp_path / "options_trades.jsonl").read_text().splitlines()
        if x.strip()
    ]
    assert len(rows) == 1
    assert [leg["fill_price_cents"] for leg in rows[0]["legs"]] == [314, 262]


def test_a_retry_after_a_recorded_failure_does_NOT_place_a_second_order(
    tmp_path: Path,
) -> None:
    """The money-path invariant, against a broker that rejects duplicates the
    way the real one does. Whatever the first session recorded, the second run
    must not add a position."""
    broker = RealisticBroker(poll_raises=True)
    _run(tmp_path, broker)
    assert broker.placed == 1
    _run(tmp_path, broker)
    assert broker.placed == 1, "a retry must never double a live position"


def test_a_genuinely_unplaced_order_is_still_reported_as_failed(tmp_path: Path) -> None:
    """Recovery must not manufacture a fill. If the broker has no record of the
    client id, the session really did fail."""

    class NeverPlaced(RealisticBroker):
        async def place_multileg_options_order(self, **kw):
            raise RuntimeError("submit exploded before reaching the broker")

    out = _run(tmp_path, NeverPlaced())
    assert out.status == "failed"
    assert not out.green


def test_recovery_that_finds_a_NON_filled_order_stays_failed(tmp_path: Path) -> None:
    """A rejected order is still a rejected order — recovery answers "what
    happened", not "please say it filled"."""

    class Rejected(RealisticBroker):
        async def get_order_by_client_id(self, client_order_id: str) -> dict:
            p = _filled_payload(self.by_client.get(client_order_id, "srv-1"), client_order_id)
            p["status"] = "rejected"
            for leg in p["legs"]:
                leg["filled_qty"] = "0"
                leg["filled_avg_price"] = None
            return p

    out = _run(tmp_path, Rejected(poll_raises=True))
    assert out.status == "failed"
    assert not out.green
    assert len(load_sessions(tmp_path / "sessions.jsonl")) == 1


def test_a_broker_without_the_recovery_method_reports_UNKNOWN(tmp_path: Path) -> None:
    """Back-compat: the recovery hook stays optional and an older adapter
    degrades rather than crashing. But it degrades to `unknown`, not `failed`.

    CORRECTED 2026-08-17. This asserted `failed`, and it is the sharpest
    instance of why that was wrong: the submit SUCCEEDS here — the broker
    returned `exchange_order_id="srv-9"` — and then every poll raises with no
    way to ask again. `failed` means "did not fill" about an order we watched
    the broker accept. Non-green either way, so no gate behaviour changes.
    """

    class NoRecovery:
        def __init__(self):
            self.placed = 0

        async def place_multileg_options_order(self, **kw):
            self.placed += 1
            return Order(
                contract_id="X",
                order_id=kw.get("order_id", ""),
                side=kw["side"],
                price_cents=abs(kw["net_price_cents"]),
                quantity=kw["qty"],
                status="new",
                exchange_order_id="srv-9",
            )

        async def get_order_raw(self, order_id: str) -> dict:
            raise TimeoutError("blip")

    out = _run(tmp_path, NoRecovery())
    assert out.status == "unknown", out.reason
    assert not out.green
    assert "did not fill" not in out.reason
