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


def test_a_NOT_FOUND_leaves_the_unknown_STANDING(tmp_path: Path) -> None:
    """Panel round 2 (7/7 in substance, OpenAI's framing): positive broker
    evidence (filled) is durable; negative evidence (404) is CONTEXTUAL —
    paper accounts rotate old orders out, an env/auth drift can 404 every
    lookup, and last-wins means a mistaken `failed` permanently disables
    correction. A 404 on an unknown therefore never auto-converts: the row
    stands, loudly, for operator adjudication. The budget hold is the honest
    cost of not fabricating a failure."""
    broker = Broker(payloads={})  # every lookup raises ContractNotFoundError
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    assert appended == []
    rows = load_sessions(tmp_path / "s.jsonl")
    assert rows[-1].status == "unknown", "a 404 must never last-wins a false failed"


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


# --- panel round 2 ---------------------------------------------------------------


def test_a_crash_gap_fill_RECOMPUTES_max_loss_from_the_legs(tmp_path: Path) -> None:
    """A fill discovered for a missing date used to carry max_loss 0 — green
    for the streak yet not a verified fill (split panel), and a legacy-zero
    unknown was a permanent silent trap (4 legs). For a defined-risk vertical
    the worst case is MECHANICAL from the payload: strikes parse from the OCC
    symbols, credit from the package price — (749-744)*100 - 71 = 42900. A
    recomputed number makes the row a fully attested, verified fill."""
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
    fill = next(r for r in appended if r.status == "filled")
    assert fill.max_loss_cents == 42_900, "recomputed from strikes + package credit"
    from sibyl.trading.sleeves.producer import _is_verified_fill

    assert _is_verified_fill(fill, sleeve_base_cents=1_000_000)


def test_a_legacy_zero_unknown_supersedes_to_a_VERIFIED_fill(tmp_path: Path) -> None:
    legacy = SessionOutcome(
        session_date="2026-08-19",
        arm=ARM,
        status="unknown",
        reason="legacy row, never stamped",
    )
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    appended = _run(tmp_path, broker, seed=[legacy])
    assert appended[0].max_loss_cents == 42_900


def test_an_UNCOMPUTABLE_worst_case_is_marked_not_silently_zero(tmp_path: Path) -> None:
    """Not a vertical (a single leg): no mechanical worst case exists. The row
    is still the truth (filled), carries 0, and SAYS why — never a silent 0
    that reads as "no fill" in the requirement check (GLM/Kimi)."""
    single = {
        "id": "srv-1",
        "status": "filled",
        "filled_qty": "1",
        "filled_avg_price": "1.00",
        "legs": [
            {
                "symbol": "SPY260918P00749000",
                "side": "sell",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "1.00",
            },
        ],
    }
    broker = Broker(payloads={f"{ARM}-2026-08-19": single})
    appended = _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    row = appended[0]
    assert row.status == "filled"
    # prior row carried 42_900 -> inherited; force the uncomputable path with
    # a legacy-zero prior instead:
    (tmp_path / "s.jsonl").unlink()
    (tmp_path / "t.jsonl").unlink()
    legacy = SessionOutcome(session_date="2026-08-19", arm=ARM, status="unknown", reason="x")
    broker2 = Broker(payloads={f"{ARM}-2026-08-19": single})
    appended2 = _run(tmp_path, broker2, seed=[legacy])
    assert appended2[0].max_loss_cents == 0
    assert "unverified max loss" in appended2[0].reason


def test_empty_not_found_exceptions_REFUSES(tmp_path: Path) -> None:
    """The whole 404-vs-unreachable distinction rests on the caller naming the
    vendor's type; an empty tuple silently reroutes every 404 into
    "unreachable" forever (3 legs). Refuse loudly instead."""
    import pytest

    with pytest.raises(ValueError, match="not_found_exceptions"):
        asyncio.run(
            reconcile_sessions(
                Broker(payloads={}),
                arm=ARM,
                sessions_path=tmp_path / "s.jsonl",
                trade_log_path=tmp_path / "t.jsonl",
                today=date(2026, 8, 20),
                not_found_exceptions=(),
            )
        )


def test_the_crash_gap_sweep_survives_a_long_weekend(tmp_path: Path) -> None:
    """3 calendar days missed a Friday submit recovered on Tuesday-after-a-
    holiday (Grok/OpenAI/Kimi): the sweep now covers 7 calendar days."""
    broker = Broker(payloads={f"{ARM}-2026-08-14": FILLED_PAYLOAD})  # Friday
    appended = _run(
        tmp_path,
        broker,
        today="2026-08-20",  # the following Thursday
        seed=[
            SessionOutcome(
                session_date="2026-08-13", arm=ARM, status="no_trade", reason="no_signal"
            )
        ],
    )
    assert any(r.session_date == "2026-08-14" and r.status == "filled" for r in appended)


def test_the_trade_log_guard_matches_the_FIELD_not_a_substring(tmp_path: Path) -> None:
    """A request_id echoed inside another entry's reason/metadata must not
    suppress the real backfill (6 legs). The sibling entry's FIELD VALUE is
    exactly the id — JSON encodes that with bare quotes, the one shape the
    old quote-wrapped substring guard false-positives on (an embedded-quotes
    reason gets backslash-escaped and would NOT pin the fix)."""
    (tmp_path / "t.jsonl").write_text(
        json.dumps(
            {
                "request_id": "some-other-order",
                "note": f"related to {ARM}-2026-08-19 investigation",
                "parent_request": f"{ARM}-2026-08-19",
            }
        )
        + "\n"
    )
    broker = Broker(payloads={f"{ARM}-2026-08-19": FILLED_PAYLOAD})
    _run(tmp_path, broker, seed=[_unknown_row("2026-08-19")])
    entries = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines() if x.strip()]
    assert any(e.get("request_id") == f"{ARM}-2026-08-19" for e in entries), (
        "the guard false-positived on a substring and suppressed the backfill"
    )
