"""One arm, one session: rule -> order -> poll -> per-leg fills -> log -> outcome.

The last missing piece of the producer rebuild. Everything it orchestrates
already exists and is verified; this is the thing that runs once per session
and either produces a fill or says exactly why it did not.

THE INVARIANT THE WHOLE GATE RESTS ON: every path out of `run_session` records
a `SessionOutcome`. `sibyl-dx-paper` cycled 390 times placing zero orders while
reporting healthy — a session that ends without a row is that failure exactly,
because a missing row is indistinguishable from a producer that never ran. So
the tests below enumerate every exit: signal, no signal, refusal, rejection,
timeout, and an exception from any injected port.

The strategy RULE is an injected port, deliberately. What the arm trades is a
pre-registration decision that gets frozen by a §9 amendment; the orchestration
around it is not, and must be testable without a market.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.markets.base import Order, Side
from sibyl.trading.sleeves.producer import SessionOutcome
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


# (500c/share width - 52c/share credit) x 100 = 44_800c, the REAL worst case
# of the 2026-08-17 live spread. The 49_966 originally recorded subtracted a
# per-share credit from a per-contract width.
def _plan(max_loss_cents: int = 44_800) -> TradePlan:
    return TradePlan(
        legs=SPREAD,
        qty=1,
        net_price_cents=-52,
        side=Side.SELL,
        max_loss_cents=max_loss_cents,
        underlying="SPY",
    )


class FakeBroker:
    """Models the two API facts that bit us: a package carries TWO ids, and the
    per-leg fill prices live on a nested re-fetch, not on the submit response."""

    def __init__(self, *, terminal: str = "filled", raise_on_place: bool = False):
        self.terminal = terminal
        self.raise_on_place = raise_on_place
        self.placed: list[dict] = []
        self.polls = 0

    async def place_multileg_options_order(self, *, legs, qty, net_price_cents, side, order_id=""):
        if self.raise_on_place:
            raise RuntimeError("broker exploded")
        self.placed.append({"legs": legs, "qty": qty, "net": net_price_cents, "side": side})
        return Order(
            # OptionLeg objects, not dicts — session zero found the runner was
            # passing plan dicts straight to a client that wants wire types.
            contract_id="+".join(sorted(leg.symbol for leg in legs)),
            order_id=order_id or "cid-1",
            side=side,
            price_cents=abs(net_price_cents),
            quantity=qty,
            status="new",
            exchange_order_id="srv-77",
        )

    async def get_order_raw(self, order_id: str) -> dict:
        self.polls += 1
        assert order_id == "srv-77", "must poll the EXCHANGE id, never the client id"
        return {
            "id": "srv-77",
            "status": self.terminal,
            "qty": "1",
            "filled_avg_price": "-0.52",
            "legs": [
                {
                    "symbol": "SPY260911P00752000",
                    "side": "sell",
                    "ratio_qty": "1",
                    "filled_qty": "1" if self.terminal == "filled" else "0",
                    "filled_avg_price": "3.14" if self.terminal == "filled" else None,
                },
                {
                    "symbol": "SPY260911P00747000",
                    "side": "buy",
                    "ratio_qty": "1",
                    "filled_qty": "1" if self.terminal == "filled" else "0",
                    "filled_avg_price": "2.62" if self.terminal == "filled" else None,
                },
            ],
        }


def _run(tmp_path: Path, rule, broker=None, *, when=None, **kw) -> SessionOutcome:
    return asyncio.run(
        run_session(
            arm="spy_put_credit_spread",
            rule=rule,
            broker=broker or FakeBroker(),
            now=when or datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "sessions.jsonl",
            trade_log_path=tmp_path / "options_trades.jsonl",
            poll_interval_s=0,
            **kw,
        )
    )


async def _rule_signal(**_):
    return _plan()


async def _rule_no_signal(**_):
    return None


# --- the produced path ------------------------------------------------------


def test_a_filled_session_records_the_evidence(tmp_path: Path) -> None:
    out = _run(tmp_path, _rule_signal)
    assert out.status == "filled"
    assert out.green
    assert out.filled_qty == 1
    assert out.max_loss_cents == 44_800
    assert out.exchange_order_id == "srv-77", "the BROKER id, which is what reconciles"
    assert out.session_date == "2026-08-17"


def test_the_trade_log_gets_PER_LEG_fill_prices(tmp_path: Path) -> None:
    """The wire that makes the sleeve ledger able to book a spread at all. The
    submit response has no per-leg prices; they come from the nested re-fetch."""
    _run(tmp_path, _rule_signal)
    rows = [
        json.loads(x)
        for x in (tmp_path / "options_trades.jsonl").read_text().splitlines()
        if x.strip()
    ]
    assert len(rows) == 1
    assert rows[0]["strategy"] == "spy_put_credit_spread"
    assert [leg["fill_price_cents"] for leg in rows[0]["legs"]] == [314, 262]


def test_the_logged_entry_BOOKS_in_the_sleeve_ledger(tmp_path: Path) -> None:
    """End to end: a session's own log entry must move sleeve state, or the
    session produced nothing measurable."""
    from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, load_trade_log

    _run(tmp_path, _rule_signal)
    entries = list(load_trade_log(tmp_path / "options_trades.jsonl"))
    states = OptionsSleeveLedger().replay(entries)
    s = states["spy_put_credit_spread"]
    assert s.positions == {"SPY260911P00752000": -1, "SPY260911P00747000": 1}
    assert s.cash_cents > 0


# --- the coded declines -----------------------------------------------------


def test_no_signal_records_a_green_no_trade_and_places_NO_order(tmp_path: Path) -> None:
    broker = FakeBroker()
    out = _run(tmp_path, _rule_no_signal, broker)
    assert out.status == "no_trade" and out.reason == "no_signal"
    assert out.green, "declining is a real observation — the producer ran and decided"
    assert broker.placed == []


def test_a_plan_over_the_sleeve_cap_is_REFUSED_before_the_broker(tmp_path: Path) -> None:
    """The last line before the broker. A plan whose max loss exceeds the cap
    must never be submitted — this is the 2026-07 sizing incident's guard, on
    the session path."""
    broker = FakeBroker()

    async def rule(**_):
        return _plan(max_loss_cents=100_001)

    out = _run(tmp_path, rule, broker)
    assert out.status == "no_trade" and out.reason == "risk_blocked"
    assert out.green, "a correctly-refused order is a producing session"
    assert broker.placed == [], "REFUSED means it never reached the broker"


def test_a_rule_that_reports_no_quotes_records_quote_unavailable(tmp_path: Path) -> None:
    async def rule(**_):
        raise LookupError("no NBBO")

    out = _run(tmp_path, rule, no_quote_exceptions=(LookupError,))
    assert out.status == "no_trade" and out.reason == "quote_unavailable"
    assert out.green


# --- the failures, none of which may be green -------------------------------


def test_a_RULE_exception_is_a_failed_session_not_a_quiet_one(tmp_path: Path) -> None:
    """A crash is not a decision. Reporting it as `no_signal` would let a
    permanently broken rule accrue a perfect liveness streak."""
    broker = FakeBroker()

    async def rule(**_):
        raise ZeroDivisionError("bug in the rule")

    out = _run(tmp_path, rule, broker)
    assert out.status == "failed"
    assert not out.green
    assert "ZeroDivisionError" in out.reason or "rule" in out.reason
    assert broker.placed == []


def test_a_BROKER_exception_with_NO_recovery_port_is_UNKNOWN(tmp_path: Path) -> None:
    """CORRECTED 2026-08-17. This asserted `failed`, which was a guess.

    `FakeBroker` has no `get_order_by_client_id`, so the producer cannot ask
    whether an order exists. Zero information is not evidence of a flat book,
    and a 7-leg panel was unanimous that asserting `failed` there is a false
    object-level claim. It is non-green either way, so the gate is unchanged.
    """
    out = _run(tmp_path, _rule_signal, FakeBroker(raise_on_place=True))
    assert out.status == "unknown"
    assert not out.green


def test_a_REJECTED_order_is_failed_not_a_coded_decline(tmp_path: Path) -> None:
    """A rejection is not the producer declining — it is the producer unable to
    execute. Coding it as `no_trade` would launder an execution fault into a
    green session."""
    out = _run(tmp_path, _rule_signal, FakeBroker(terminal="rejected"))
    assert out.status == "failed"
    assert not out.green
    assert "rejected" in out.reason


def test_an_order_STILL_WORKING_after_the_poll_budget_is_UNKNOWN(tmp_path: Path) -> None:
    """CORRECTED 2026-08-17, and this test WAS the defect.

    It asserted that a still-working order is `failed` — "did not fill" — for
    an order that is live and will resolve after the process exits. With
    `time_in_force=day` the exposure runs to the close. Measured before the
    fix: such a session recorded `failed` and wrote nothing to the trade log,
    so a later fill went unrecorded.
    """
    out = _run(tmp_path, _rule_signal, FakeBroker(terminal="new"), max_polls=3)
    assert out.status == "unknown"
    assert not out.green
    assert "no terminal state" in out.reason
    assert "new" in out.reason, "the row must carry the last status the broker gave"
    assert "did not fill" not in out.reason, "that is the claim this status cannot support"


def test_EVERY_exit_path_writes_a_session_row(tmp_path: Path) -> None:
    """The invariant. A session that ends without a row is indistinguishable
    from a producer that never ran — which is the original failure."""
    from sibyl.trading.sleeves.producer import load_sessions

    async def boom(**_):
        raise RuntimeError("x")

    for rule, broker in (
        (_rule_signal, FakeBroker()),
        (_rule_no_signal, FakeBroker()),
        (boom, FakeBroker()),
        (_rule_signal, FakeBroker(terminal="rejected")),
        (_rule_signal, FakeBroker(raise_on_place=True)),
    ):
        d = tmp_path / f"case{id(rule)}{id(broker)}"
        d.mkdir()
        _run(d, rule, broker)
        assert len(load_sessions(d / "sessions.jsonl")) == 1, "one row per session, always"


# --- session identity and idempotency ---------------------------------------


def test_the_session_date_comes_from_the_MARKET_calendar(tmp_path: Path) -> None:
    """23:55Z is 19:55 ET the same Monday — not Tuesday. Deriving the session
    from UTC would let two evening runs count as two sessions."""
    out = _run(tmp_path, _rule_no_signal, when=datetime(2026, 8, 17, 23, 55, tzinfo=UTC))
    assert out.session_date == "2026-08-17"
    out2 = _run(tmp_path, _rule_no_signal, when=datetime(2026, 8, 18, 0, 5, tzinfo=UTC))
    assert out2.session_date == "2026-08-17", "same market session, ten minutes later"


def test_a_NAIVE_clock_is_refused(tmp_path: Path) -> None:
    with pytest.raises(Exception, match="naive|timezone|aware"):
        _run(tmp_path, _rule_no_signal, when=datetime(2026, 8, 17, 18, 0))


def test_a_SECOND_run_in_the_same_session_does_not_place_another_order(
    tmp_path: Path,
) -> None:
    """Idempotency on the money path. A timer that double-fires, or an operator
    re-run, must not double the position — the crypto spot-prices double-fire
    incident, on the order path this time."""
    broker = FakeBroker()
    first = _run(tmp_path, _rule_signal, broker)
    assert first.green and len(broker.placed) == 1

    second = _run(tmp_path, _rule_signal, broker)
    assert len(broker.placed) == 1, "no second order for the same session"
    assert second.session_date == first.session_date


def test_a_FAILED_session_does_not_wedge_the_arm_but_never_doubles_it() -> None:
    """CORRECTED 2026-08-17 after measuring the live API.

    This test previously asserted that a retry after a failed session DOES
    place another order. That passed only because this file's fake ignores
    client_order_id uniqueness — the real Alpaca rejects a re-used id with
    "client_order_id must be unique", and `run_session` uses a stable
    f"{arm}-{session_date}". So against the real broker a same-session retry
    CANNOT place a second order, which is the correct money-path behaviour.

    The genuine requirement is in test_session_recovery.py, against a fake that
    models the rejection: a filled-but-unpolled order is RECOVERED by client id
    rather than orphaned, and a retry never doubles a live position.
    """
