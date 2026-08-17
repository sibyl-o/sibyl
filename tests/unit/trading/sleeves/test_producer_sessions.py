"""Five green sessions — the precondition for registering a campaign member.

The plan's step 3 (docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md):
the arm must produce a fill or an explicit coded `no_trade` reason on five
CONSECUTIVE sessions before Wave-3b registers it. Never again commit a 30-day
window to an arm that has not traded.

Two things in that sentence are load-bearing and both are easy to fake:

**"explicit coded"** — if any string counts as a reason, "ok" counts, and the
gate is decorative. A reason must come from a pre-declared vocabulary. That
vocabulary is deliberately small and deliberately includes the unflattering
codes (`no_signal`, `risk_blocked`, `quote_unavailable`), because the honest
outcomes are the ones a producer will actually hit.

**"consecutive"** — counting log entries instead of sessions lets five runs
spread over a month with silent gaps satisfy the gate. A session the producer
never ran is not a green session; it is a missing one, and it breaks the
streak. This is the same business-day-adjacency argument the returns writer
already makes about NAV rows, applied to the thing that produces them.

`sibyl-strat@` sat disabled with zero instances ever started while the
measurement timers ran happily, so "the service is active" is explicitly NOT
success anywhere in here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.trading.sleeves.producer import (
    NO_TRADE_REASONS,
    REQUIRED_GREEN_SESSIONS,
    SessionOutcome,
    append_session,
    green_session_streak,
    load_sessions,
)


def _filled(date_iso: str, arm: str = "spy_debit_call") -> SessionOutcome:
    return SessionOutcome(
        session_date=date_iso,
        arm=arm,
        status="filled",
        reason="filled",
        symbol="SPY260918C00850000",
        exchange_order_id=f"oid-{date_iso}",
        filled_qty=1,
        max_loss_cents=1200,
    )


def _no_trade(date_iso: str, reason: str, arm: str = "spy_debit_call") -> SessionOutcome:
    return SessionOutcome(session_date=date_iso, arm=arm, status="no_trade", reason=reason)


# --- what counts as green ---------------------------------------------------


def test_a_fill_is_green() -> None:
    assert _filled("2026-08-17").green


@pytest.mark.parametrize("reason", sorted(NO_TRADE_REASONS))
def test_every_declared_no_trade_reason_is_green(reason: str) -> None:
    """A producer that correctly declines to trade has still PRODUCED — it ran,
    it evaluated, it recorded why. That is the observation the campaign wants."""
    assert _no_trade("2026-08-17", reason).green


def test_an_UNDECLARED_no_trade_reason_is_NOT_green() -> None:
    """The teeth. If any string counted, "ok" would count and the gate would be
    decorative."""
    out = _no_trade("2026-08-17", "everything is fine")
    assert not out.green
    assert "everything is fine" in out.explain


def test_an_EMPTY_reason_is_not_green() -> None:
    assert not _no_trade("2026-08-17", "").green


def test_a_FAILED_session_is_not_green_even_with_a_declared_reason() -> None:
    """A crash is not a decision. `status` and `reason` are separate fields on
    purpose — borrowing a legitimate no-trade code must not launder a failure."""
    out = SessionOutcome(
        session_date="2026-08-17",
        arm="spy_debit_call",
        status="failed",
        reason="no_signal",
    )
    assert not out.green


def test_a_fill_with_zero_quantity_is_NOT_green() -> None:
    """ "Success is never 'the service is active'." A filled status carrying no
    contracts is the same claim wearing better clothes."""
    out = SessionOutcome(
        session_date="2026-08-17",
        arm="spy_debit_call",
        status="filled",
        reason="filled",
        symbol="SPY260918C00850000",
        filled_qty=0,
    )
    assert not out.green


# --- the streak -------------------------------------------------------------


def test_five_consecutive_green_sessions_reach_the_bar() -> None:
    days = ["2026-08-17", "2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21"]
    assert green_session_streak([_filled(d) for d in days]) == 5
    assert REQUIRED_GREEN_SESSIONS == 5


def test_a_weekend_does_not_break_the_streak() -> None:
    """Fri 08-21 → Mon 08-24 is one session apart. The market's calendar is the
    unit, not the wall clock."""
    days = ["2026-08-20", "2026-08-21", "2026-08-24", "2026-08-25", "2026-08-26"]
    assert green_session_streak([_filled(d) for d in days]) == 5


def test_a_SKIPPED_session_breaks_the_streak() -> None:
    """The gate this test exists for: five runs spread over a month with silent
    gaps must NOT satisfy "five consecutive sessions". A session the producer
    never ran is missing, not green."""
    days = ["2026-08-17", "2026-08-18", "2026-08-20", "2026-08-21", "2026-08-24"]
    assert green_session_streak([_filled(d) for d in days]) == 3


def test_a_non_green_session_resets_the_streak_to_zero() -> None:
    outcomes = [
        _filled("2026-08-17"),
        _filled("2026-08-18"),
        _no_trade("2026-08-19", "made something up"),
        _filled("2026-08-20"),
        _filled("2026-08-21"),
    ]
    assert green_session_streak(outcomes) == 2


def test_the_streak_counts_from_the_END_not_the_best_run() -> None:
    """A gate must read the CURRENT state. Ten green sessions followed by a
    failure means the arm is broken now, whatever it managed last month."""
    outcomes = [_filled(d) for d in ("2026-08-17", "2026-08-18", "2026-08-19")]
    outcomes.append(_no_trade("2026-08-20", "not a real code"))
    assert green_session_streak(outcomes) == 0


def test_out_of_order_entries_are_sorted_before_counting() -> None:
    days = ["2026-08-19", "2026-08-17", "2026-08-21", "2026-08-18", "2026-08-20"]
    assert green_session_streak([_filled(d) for d in days]) == 5


def test_two_entries_for_ONE_session_count_once(tmp_path: Path) -> None:
    """A retry inside the same session is one observation, not two. Otherwise
    five reruns in one afternoon clear a five-session gate."""
    outcomes = [_filled("2026-08-17"), _filled("2026-08-17"), _filled("2026-08-18")]
    assert green_session_streak(outcomes) == 2


def test_a_same_session_RETRY_supersedes_its_earlier_attempt() -> None:
    """Last write wins within a session: a producer that failed, was fixed, and
    then filled had a green session. The earlier attempt is history, not a
    permanent mark."""
    outcomes = [
        _no_trade("2026-08-17", "not a real code"),
        _filled("2026-08-17"),
        _filled("2026-08-18"),
    ]
    assert green_session_streak(outcomes) == 2


def test_no_sessions_is_a_streak_of_zero() -> None:
    assert green_session_streak([]) == 0


# --- the durable log --------------------------------------------------------


def test_a_session_round_trips_through_the_log(tmp_path: Path) -> None:
    p = tmp_path / "sessions.jsonl"
    append_session(p, _filled("2026-08-17"))
    append_session(p, _no_trade("2026-08-18", "no_signal"))
    back = load_sessions(p)
    assert [o.session_date for o in back] == ["2026-08-17", "2026-08-18"]
    assert back[0].exchange_order_id == "oid-2026-08-17"
    assert back[1].reason == "no_signal"
    assert green_session_streak(back) == 2


def test_the_log_is_APPEND_only_a_rerun_does_not_erase_history(tmp_path: Path) -> None:
    """The evidence a gate reads must not be rewritable by the thing it judges."""
    p = tmp_path / "sessions.jsonl"
    append_session(p, _no_trade("2026-08-17", "not a real code"))
    append_session(p, _filled("2026-08-17"))
    assert len(p.read_text().splitlines()) == 2, "both attempts stay on disk"
    assert green_session_streak(load_sessions(p)) == 1


def test_a_corrupt_line_is_skipped_not_fatal(tmp_path: Path) -> None:
    p = tmp_path / "sessions.jsonl"
    append_session(p, _filled("2026-08-17"))
    with p.open("a") as fh:
        fh.write("NOT JSON\n")
    append_session(p, _filled("2026-08-18"))
    assert green_session_streak(load_sessions(p)) == 2


def test_a_missing_log_reads_as_no_sessions(tmp_path: Path) -> None:
    assert load_sessions(tmp_path / "nope.jsonl") == []
    assert green_session_streak(load_sessions(tmp_path / "nope.jsonl")) == 0


def test_the_log_row_carries_the_evidence_not_just_the_verdict(tmp_path: Path) -> None:
    """The `doctor/probe.py` convention: a verdict ships the values it was
    derived from, so a reader can disagree with it."""
    p = tmp_path / "sessions.jsonl"
    append_session(p, _filled("2026-08-17"))
    row = json.loads(p.read_text().splitlines()[0])
    assert row["symbol"] == "SPY260918C00850000"
    assert row["exchange_order_id"] == "oid-2026-08-17"
    assert row["filled_qty"] == 1
    assert row["max_loss_cents"] == 1200
    assert row["green"] is True
