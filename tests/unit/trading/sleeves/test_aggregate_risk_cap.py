"""The sleeve cap was PER-ORDER only; nothing bounded the OPEN BOOK.

Panel finding (2 of 7 legs independently), 2026-08-18, confirmed against
source: `assert_max_loss_within_sleeve` checks one order against 10% of the
sleeve base and passes — and the arm opens one position per day at 25-50 DTE,
so positions ACCUMULATE. ~30 concurrent $5-wide spreads is ~$12,800 of defined
risk on a $10,000 sleeve, with every individual order having passed its check.
The 2026-07 sizing incident ($39,886 of exposure on a $10k sleeve) was this
same shape one level down: each decision locally legal, the sum unbounded.

THE CAP: before submitting, the producer sums the max losses of its own OPEN
positions — filled or `unknown` (an unknown may be live; not-knowing must cost
budget, not grant it) — and refuses the new order if `open + new > cap`. The
refusal is the COARSE coded decline `position_limit`, which already exists in
NO_TRADE_REASONS ("the arm already holds its permitted exposure"): green,
because a full book that refuses more risk is a producer doing its job.

WHAT COUNTS AS OPEN is decided from the arm's own session rows, not from the
broker's positions endpoint — the paper account is SHARED across strategies
(AAPL/KLAC positions belong to other arms), and this cap must never charge one
arm for another's book. A row ages out when every parseable leg expiry is
strictly before the session date; a counted row whose symbol cannot be parsed
stays open FOREVER (fail-closed: unparseable risk is risk, and the writer is
ours, so an unparseable symbol is a bug upstream, not a licence).

Partial fills are deliberately NOT modelled here: a partial records `failed`
with max_loss 0 because the number would describe a hedge that does not exist.
A partial is non-green, breaks the streak, and demands a human — this cap does
not pretend to price an undefined-risk position.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Side
from sibyl.trading.sleeves.producer import (
    AGGREGATE_OPEN_RISK_CAP_PCT,
    SessionOutcome,
    append_session,
    load_sessions,
    max_open_risk_cents,
    open_risk_cents,
)
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

ARM = "spy_put_credit_spread"

# Expiries relative to the test's session date, 2026-08-18.
LIVE = "SPY260918P00745000+SPY260918P00740000"  # expires 2026-09-18
DEAD = "SPY260807P00700000+SPY260807P00695000"  # expired 2026-08-07


def _row(
    status: str = "filled",
    *,
    arm: str = ARM,
    symbol: str = LIVE,
    max_loss: int = 42_700,
    day: str = "2026-08-10",
) -> SessionOutcome:
    return SessionOutcome(
        session_date=day,
        arm=arm,
        status=status,
        reason=status,
        symbol=symbol,
        exchange_order_id="srv-x",
        filled_qty=1 if status == "filled" else 0,
        max_loss_cents=max_loss,
    )


# --- the pure function -------------------------------------------------------


def test_open_filled_rows_sum() -> None:
    rows = [_row(day="2026-08-10"), _row(day="2026-08-11"), _row(day="2026-08-12")]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-18") == 3 * 42_700


def test_expired_rows_free_their_budget() -> None:
    rows = [_row(symbol=DEAD), _row(symbol=LIVE)]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-18") == 42_700


def test_expiry_day_itself_still_counts() -> None:
    """A position expiring TODAY is live until the close; it ages out the day
    after, matching the sleeve settlement convention (strictly before as_of)."""
    rows = [_row(symbol=DEAD)]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-07") == 42_700
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-08") == 0


def test_other_arms_rows_never_charge_this_arm() -> None:
    rows = [_row(arm="some_other_arm"), _row()]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-18") == 42_700


def test_failed_and_no_trade_rows_carry_no_open_risk() -> None:
    rows = [_row("failed", max_loss=42_700), _row("no_trade", max_loss=42_700)]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-18") == 0


def test_an_UNKNOWN_row_counts_as_open() -> None:
    """Not-knowing must COST budget, never grant it. An unknown row may be a
    live position; treating it as flat is the phantom-flat lie with a budget
    attached."""
    rows = [_row("unknown")]
    assert open_risk_cents(rows, arm=ARM, as_of="2026-08-18") == 42_700


def test_an_unparseable_symbol_on_a_counted_row_stays_open_forever() -> None:
    """Fail-closed. We write these symbols ourselves, so unparseable means a
    bug upstream — and unparseable risk must be counted, not waved through."""
    rows = [_row(symbol="not-an-occ-symbol")]
    assert open_risk_cents(rows, arm=ARM, as_of="2199-01-01") == 42_700


def test_the_cap_is_a_fraction_of_the_sleeve_base() -> None:
    assert max_open_risk_cents(sleeve_base_cents=1_000_000) == int(
        1_000_000 * AGGREGATE_OPEN_RISK_CAP_PCT
    )


# --- the gate in run_session -------------------------------------------------

SPREAD = [
    {"symbol": "SPY260918P00745000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260918P00740000", "side": "buy", "ratio_qty": 1},
]


class Broker:
    def __init__(self) -> None:
        self.placed: list[dict] = []

    async def place_multileg_options_order(self, **kw):
        self.placed.append(kw)

        class _Ord:
            exchange_order_id = "srv-1"
            order_id = "srv-1"

        return _Ord()

    async def get_order_raw(self, oid):
        return {
            "id": "srv-1",
            "status": "filled",
            "qty": "1",
            "legs": [
                {
                    "symbol": s["symbol"],
                    "side": s["side"],
                    "ratio_qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "3.00",
                }
                for s in SPREAD
            ],
        }


async def _rule(**_):
    return TradePlan(
        legs=SPREAD,
        qty=1,
        net_price_cents=-73,
        side=Side.SELL,
        max_loss_cents=42_700,
        underlying="SPY",
    )


def _run(tmp_path: Path, broker, day: int = 18):
    return asyncio.run(
        run_session(
            arm=ARM,
            rule=_rule,
            broker=broker,
            now=datetime(2026, 8, day, 15, 0, tzinfo=UTC),
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
            max_polls=2,
        )
    )


def _seed(tmp_path: Path, *rows: SessionOutcome) -> None:
    for r in rows:
        append_session(tmp_path / "s.jsonl", r)


def test_a_FULL_book_declines_instead_of_stacking_risk(tmp_path: Path) -> None:
    """Two open spreads (~854 of a 1000-cap in dollars) leave no room for a
    third. The refusal is a coded, GREEN decline — the arm evaluated and
    refused — and, decisively, NO order reaches the broker."""
    _seed(tmp_path, _row(day="2026-08-14"), _row(day="2026-08-17"))
    broker = Broker()
    out = _run(tmp_path, broker)
    assert broker.placed == [], "the refusal must happen BEFORE the broker"
    assert out.status == "no_trade"
    assert out.reason == "position_limit"
    assert out.green


def test_a_book_with_room_still_trades(tmp_path: Path) -> None:
    """The control: one open spread leaves room for a second. The cap must
    bound accumulation, not disable the arm."""
    _seed(tmp_path, _row(day="2026-08-17"))
    broker = Broker()
    out = _run(tmp_path, broker)
    assert len(broker.placed) == 1
    assert out.status == "filled" and out.green, out.reason


def test_expired_positions_free_the_budget_in_the_gate(tmp_path: Path) -> None:
    """Yesterday's book rolling off is what makes the cap a rolling window
    rather than a lifetime fuse."""
    _seed(tmp_path, _row(symbol=DEAD, day="2026-08-01"), _row(symbol=DEAD, day="2026-08-04"))
    broker = Broker()
    out = _run(tmp_path, broker)
    assert len(broker.placed) == 1
    assert out.status == "filled", out.reason


def test_UNKNOWN_rows_consume_budget_in_the_gate(tmp_path: Path) -> None:
    _seed(tmp_path, _row("unknown", day="2026-08-14"), _row("unknown", day="2026-08-17"))
    broker = Broker()
    out = _run(tmp_path, broker)
    assert broker.placed == []
    assert out.status == "no_trade" and out.reason == "position_limit"


def test_the_cap_refusal_writes_exactly_one_session_row(tmp_path: Path) -> None:
    _seed(tmp_path, _row(day="2026-08-14"), _row(day="2026-08-17"))
    _run(tmp_path, Broker())
    rows = load_sessions(tmp_path / "s.jsonl")
    assert len(rows) == 3  # 2 seeded + exactly 1 for this session


def test_a_book_that_exactly_consumes_the_cap_is_allowed(tmp_path: Path) -> None:
    """The boundary, pinned: `open + new > cap` refuses, so a book landing
    EXACTLY on the cap still trades. The cap is a ceiling, not a strict bound —
    flipping `>` to `>=` would quietly shrink the budget by one order."""
    # 42_700 open + 42_700 new = 85_400; cap is 100_000 -> room. Seed a filler
    # row that brings open to exactly cap - plan.max_loss.
    _seed(
        tmp_path,
        _row(day="2026-08-14"),
        _row(day="2026-08-17", max_loss=100_000 - 2 * 42_700),
    )
    broker = Broker()
    out = _run(tmp_path, broker)
    assert len(broker.placed) == 1, out.reason
    assert out.status == "filled"


# --- unknown rows must CARRY their risk so the cap can count them -------------


class SubmitRaisesUnreachable:
    """Submit raises; recovery is unreachable — the canonical `unknown`."""

    async def place_multileg_options_order(self, **kw):
        raise TimeoutError("read timeout")

    async def get_order_raw(self, oid):
        raise AssertionError("not reached")

    async def get_order_by_client_id(self, cid):
        raise ConnectionError("down")


def test_an_unknown_outcome_row_carries_symbol_and_max_loss(tmp_path: Path) -> None:
    """An `unknown` row used to carry symbol="" and max_loss 0, which would make
    it invisible to this cap — a maybe-live position costing nothing. The plan
    is in scope at every _unknown call site that follows a submit, so the row
    records what MAY be live: the structure's legs and its computed worst case.
    """
    out = _run(tmp_path, SubmitRaisesUnreachable())
    assert out.status == "unknown"
    assert out.max_loss_cents == 42_700, "a maybe-live position must cost budget"
    assert "SPY260918P00745000" in out.symbol
    row = load_sessions(tmp_path / "s.jsonl")[0]
    assert row.max_loss_cents == 42_700
    assert "SPY260918P00745000" in row.symbol


def test_yesterdays_unknown_blocks_today_until_it_ages_out(tmp_path: Path) -> None:
    """End to end: an unknown yesterday + capacity for barely one more means
    today's session must decline rather than stack a maybe-doubled book."""
    _run(tmp_path, SubmitRaisesUnreachable())  # day 18 -> unknown, 42_700 open
    _seed(tmp_path, _row(day="2026-08-19"))  # plus one real fill
    broker = Broker()
    out = _run(tmp_path, broker, day=20)
    assert broker.placed == []
    assert out.status == "no_trade" and out.reason == "position_limit"
