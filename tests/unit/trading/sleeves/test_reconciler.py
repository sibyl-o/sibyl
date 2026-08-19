"""The session reconciler (P3, #1893) — resolves what the runner could not know.

An `unknown` row is honest at the moment it is written; it does not have to
stay the last word. The reconciler runs inside the daily oneshot BEFORE the
gates (single writer preserved), asks the broker what became of each
unresolved order by its deterministic client id (`{arm}-{date}`), and appends
a SUPERSEDING row — history is never edited; the risk counter and the streak
already collapse last-wins per session date, built for exactly these rows.

The live case that motivates every test here: 2026-08-19's order filled AFTER
the poll budget. The session row honestly says `unknown`, the trade log has no
entry, and the campaign's verified-fill requirement is waiting on precisely
this machinery.

STATUS SEMANTICS (one deliberate divergence from #1893's sketch): a
terminal-UNFILLED order supersedes as ``failed``, NOT ``no_trade``. The
sketch said no_trade "releases budget" — but failed releases budget equally
(only filled/unknown count), and no_trade is a GREEN coded decline: the arm
did not decline, it placed an order that died. "A rejection is not the
producer DECLINING" is the runner's own doctrine, and the reconciler must not
launder a failed execution into a green session a day later.

Fail-closed everywhere: unreachable -> unknown stands; still-working -> stands;
ambiguity never resolves in the flattering direction.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

from sibyl.markets.base import ContractNotFoundError
from sibyl.trading.sleeves.producer import (
    SessionOutcome,
    append_session,
    green_session_streak,
    load_sessions,
)
from sibyl.trading.sleeves.reconciler import reconcile_sessions

ARM = "spy_put_credit_spread"

FILLED_PAYLOAD = {
    "id": "251cf714-f78d-4310-919b-aaf644ba4f94",
    "status": "filled",
    "filled_qty": "1",
    "filled_avg_price": "-0.71",
    "legs": [
        {
            "symbol": "SPY260918P00749000",
            "side": "sell",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "4.72",
        },
        {
            "symbol": "SPY260918P00744000",
            "side": "buy",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "4.01",
        },
    ],
}


class Broker:
    def __init__(self, *, payloads: dict[str, dict] | None = None, exc: Exception | None = None):
        self.payloads = payloads or {}
        self.exc = exc
        self.asked: list[str] = []

    async def get_order_by_client_id(self, client_order_id: str) -> dict:
        self.asked.append(client_order_id)
        if self.exc is not None:
            raise self.exc
        if client_order_id not in self.payloads:
            raise ContractNotFoundError(f"Not found: {client_order_id}")
        return self.payloads[client_order_id]


def _unknown_row(
    day: str, *, symbol: str = "SPY260918P00749000+SPY260918P00744000"
) -> SessionOutcome:
    return SessionOutcome(
        session_date=day,
        arm=ARM,
        status="unknown",
        reason="order reached no terminal state",
        symbol=symbol,
        max_loss_cents=42_900,
    )


def _run(tmp_path: Path, broker, *, today: str = "2026-08-20", seed=()) -> list[SessionOutcome]:
    for row in seed:
        append_session(tmp_path / "s.jsonl", row)
    return asyncio.run(
        reconcile_sessions(
            broker,
            arm=ARM,
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            today=date.fromisoformat(today),
            not_found_exceptions=(ContractNotFoundError,),
        )
    )


# --- the motivating case: filled after the poll budget -------------------------


def test_a_filled_unknown_supersedes_to_a_VERIFIED_fill(tmp_path: Path) -> None:
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert len(appended) == 1
    row = appended[0]
    assert row.status == "filled"
    assert row.session_date == "2026-08-19"
    assert row.exchange_order_id == "251cf714-f78d-4310-919b-aaf644ba4f94"
    assert row.filled_qty == 1
    assert "reconciler" in row.reason, "provenance: a superseding row must say who wrote it"
    # last-wins: the streak and the gate now see a green, verified fill
    rows = load_sessions(tmp_path / "s.jsonl")
    assert green_session_streak(rows, arm=ARM) >= 1


def test_the_fill_backfills_the_trade_log_with_per_leg_cents(tmp_path: Path) -> None:
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    entries = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert len(entries) == 1
    by_symbol = {leg["symbol"]: leg["fill_price_cents"] for leg in entries[0]["legs"]}
    assert by_symbol == {"SPY260918P00749000": 472, "SPY260918P00744000": 401}
    assert entries[0]["request_id"] == f"{ARM}-2026-08-19"


def test_reconciling_twice_appends_NOTHING_the_second_time(tmp_path: Path) -> None:
    """Idempotent: the superseding row makes the date's latest row terminal, so
    a second pass has nothing unresolved — and the trade log gains no twin."""
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    second = _run(tmp_path, broker)
    assert second == []
    entries = [x for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert len(entries) == 1


# --- terminal-unfilled: failed, never a green decline ---------------------------


def test_a_terminal_UNFILLED_unknown_supersedes_to_FAILED_not_no_trade(tmp_path: Path) -> None:
    """The deliberate divergence from #1893's sketch, pinned: the arm did not
    DECLINE — it placed an order that died. no_trade would fabricate a green
    session a day after the fact."""
    expired = {"id": "srv-9", "status": "expired", "filled_qty": "0", "legs": []}
    broker = Broker(payloads={f"{ARM}-2026-08-19": expired})
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert len(appended) == 1
    assert appended[0].status == "failed"
    assert "expired" in appended[0].reason and "reconciler" in appended[0].reason
    rows = load_sessions(tmp_path / "s.jsonl")
    assert green_session_streak(rows, arm=ARM) == 0, "a died order must not extend the streak"
    assert not (tmp_path / "t.jsonl").exists()


def test_a_PARTIALLY_filled_terminal_order_supersedes_to_failed_WITH_residue(
    tmp_path: Path,
) -> None:
    """One leg filled, then canceled: the superseding failed row carries the
    legs (the residue marker), so `has_unresolved_partial` blocks new risk —
    and the filled leg reaches the trade log as a partial."""
    partial = {
        "id": "srv-7",
        "status": "canceled",
        "filled_qty": "0",
        "legs": [
            {
                "symbol": "SPY260918P00749000",
                "side": "sell",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "4.72",
            },
            {
                "symbol": "SPY260918P00744000",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "0",
                "filled_avg_price": None,
            },
        ],
    }
    broker = Broker(payloads={f"{ARM}-2026-08-19": partial})
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert appended[0].status == "failed"
    assert appended[0].symbol, "residue legs must be stamped so the risk gate blocks"
    entries = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert entries and entries[0]["status"] == "partial"


# --- fail-closed standings -------------------------------------------------------


def test_an_UNREACHABLE_broker_leaves_the_unknown_standing(tmp_path: Path) -> None:
    broker = Broker(exc=ConnectionError("down"))
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert appended == []
    rows = load_sessions(tmp_path / "s.jsonl")
    assert rows[-1].status == "unknown"


def test_a_NOT_FOUND_next_day_supersedes_to_failed(tmp_path: Path) -> None:
    """The 404-index-lag caveat applies to lookups seconds after a lost submit;
    a day later, a 404 is the broker's settled answer: no order ever existed."""
    broker = Broker(payloads={})  # every lookup raises ContractNotFoundError
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert len(appended) == 1
    assert appended[0].status == "failed"
    assert "no record" in appended[0].reason


def test_a_SAME_DAY_unknown_is_left_alone(tmp_path: Path) -> None:
    """Index lag is plausible within the day, and the order may still be
    working — the reconciler only touches dates BEFORE today."""
    broker = Broker(payloads={f"{ARM}-2026-08-20": FILLED_PAYLOAD})
    appended = _run(tmp_path, broker, today="2026-08-20", seed=[_unknown_row("2026-08-20")])
    assert appended == []
    # The crash-gap sweep may probe MISSING prior dates; today's id must not
    # be among anything asked.
    assert f"{ARM}-2026-08-20" not in broker.asked


def test_a_STILL_WORKING_payload_leaves_the_unknown_standing(tmp_path: Path) -> None:
    working = {"id": "srv-9", "status": "accepted", "filled_qty": "0", "legs": []}
    broker = Broker(payloads={f"{ARM}-2026-08-19": working})
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert appended == []


# --- the crash gap: a missing row with a live order -------------------------------


def test_a_MISSING_row_with_a_filled_order_gets_its_first_row(tmp_path: Path) -> None:
    """Fill-then-crash-before-append: the broker holds a fill for a date with
    NO session row. The reconciler writes that date's FIRST row rather than
    letting the position stay priced as flat forever."""
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    appended = _run(
        tmp_path,
        broker,
        seed=[
            SessionOutcome(
                session_date="2026-08-18", arm=ARM, status="no_trade", reason="no_signal"
            )
        ],
    )
    assert any(r.session_date == "2026-08-19" and r.status == "filled" for r in appended)


def test_a_MISSING_row_with_NO_order_stays_missing(tmp_path: Path) -> None:
    """No row and no order means the runner never reached a submit — writing
    anything would fabricate a session that never happened."""
    broker = Broker(payloads={})
    appended = _run(
        tmp_path,
        broker,
        seed=[
            SessionOutcome(
                session_date="2026-08-18", arm=ARM, status="no_trade", reason="no_signal"
            )
        ],
    )
    assert appended == []


def test_resolved_dates_are_never_re_queried(tmp_path: Path) -> None:
    broker = Broker(payloads={})
    _run(
        tmp_path,
        broker,
        seed=[
            SessionOutcome(session_date="2026-08-15", arm=ARM, status="failed", reason="x"),
            SessionOutcome(
                session_date="2026-08-18", arm=ARM, status="no_trade", reason="no_signal"
            ),
        ],
    )
    assert f"{ARM}-2026-08-15" not in broker.asked
    assert f"{ARM}-2026-08-18" not in broker.asked
