"""Panel findings, 2026-08-17 — the false-pass paths a 7-leg review found.

Each test names the finding and how many legs raised it. Grouped by what the
defect would actually cause, because that is what decides severity here: a gate
that reports evidence it does not have is the failure mode this whole rebuild
exists to prevent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.trading.sleeves.producer import (
    SessionOutcome,
    green_session_streak,
)
from sibyl.trading.sleeves.returns_writer import (
    HistoryUnreadableError,
    append_nav_point,
    unattested_row_count,
)


def _g(date_iso: str, arm: str = "a") -> SessionOutcome:
    return SessionOutcome(
        session_date=date_iso, arm=arm, status="filled", reason="filled", filled_qty=1
    )


# --- FALSE PASS: future-dated sessions (7/7 legs) ---------------------------


def test_FUTURE_dated_sessions_do_not_count(monkeypatch) -> None:
    """7/7 legs. `date.fromisoformat` accepts any calendar date and nothing
    checked it against today, so five future-dated green rows on consecutive
    business days returned a streak of 5 — a gate cleared by rows describing
    sessions that have not happened.
    """
    days = ["2099-01-04", "2099-01-05", "2099-01-06", "2099-01-07", "2099-01-08"]
    assert green_session_streak([_g(d) for d in days], as_of="2026-08-17") == 0


def test_a_future_row_does_not_break_a_real_streak_it_is_IGNORED() -> None:
    """A clock-skewed row must not destroy legitimate evidence either — the
    honest treatment is to disregard it, not to fail the arm for it."""
    outcomes = [_g(d) for d in ("2026-08-17", "2026-08-18")] + [_g("2099-01-01")]
    assert green_session_streak(outcomes, as_of="2026-08-18") == 2


def test_TODAY_still_counts() -> None:
    """The cap is future-dated, not same-day — a producer that ran this morning
    has produced today."""
    assert green_session_streak([_g("2026-08-17")], as_of="2026-08-17") == 1


# --- FALSE PASS: cross-arm stitching (2/7 legs: openai, glm) ----------------


def test_sessions_from_DIFFERENT_arms_cannot_stitch_into_one_streak() -> None:
    """openai + glm. The function neither took an arm nor partitioned by one,
    so five consecutive dates contributed by five DIFFERENT arms produced a
    streak of 5 — and the gate registers a single arm.
    """
    outcomes = [
        _g("2026-08-17", arm="alpha"),
        _g("2026-08-18", arm="beta"),
        _g("2026-08-19", arm="gamma"),
        _g("2026-08-20", arm="delta"),
        _g("2026-08-21", arm="epsilon"),
    ]
    # alpha genuinely produced ONE session (08-17), which is what it should
    # read. Before the arm filter this returned 5 — four of them other arms'.
    assert green_session_streak(outcomes, arm="alpha", as_of="2026-08-21") == 1
    assert green_session_streak(outcomes, as_of="2026-08-21") == 5, (
        "unfiltered, the five arms still stitch — which is why the gate must pass an arm"
    )


def test_one_arms_red_session_cannot_overwrite_anothers_green_one() -> None:
    """glm: same-date rows from different arms collided in the dedup dict, so
    whichever was read last silently decided both arms' history."""
    outcomes = [
        _g("2026-08-17", arm="alpha"),
        SessionOutcome(session_date="2026-08-17", arm="beta", status="failed", reason="crash"),
    ]
    assert green_session_streak(outcomes, arm="alpha", as_of="2026-08-17") == 1


def test_omitting_the_arm_still_works_for_a_single_arm_log() -> None:
    """Backwards-compatible: a log that only ever holds one arm needs no filter."""
    assert green_session_streak([_g("2026-08-17"), _g("2026-08-18")], as_of="2026-08-18") == 2


# --- FALSE PASS: unattested_row_count fails OPEN (7/7 legs) -----------------


def test_an_UNREADABLE_history_RAISES_rather_than_reporting_zero(tmp_path: Path) -> None:
    """7/7 legs, and the sharpest of them: returning 0 for an unreadable file
    means chmod, truncation or a non-UTF8 byte reads as "nothing unattested" —
    a measurement-honesty counter that reports PERFECT HONESTY exactly when it
    cannot see. Treating unknown as clean is the same epistemic error that let
    the phantom rows pass M2 in the first place.
    """
    p = tmp_path / "history_a.jsonl"
    p.write_bytes(b"\xff\xfe not utf-8 at all\n")
    with pytest.raises(HistoryUnreadableError, match="unreadable|cannot"):
        unattested_row_count(p)


def test_a_MISSING_history_is_still_a_legitimate_zero(tmp_path: Path) -> None:
    """Absent and unreadable must stay distinguishable: an arm with no history
    genuinely has no unattested rows."""
    assert unattested_row_count(tmp_path / "nope.jsonl") == 0


def test_a_corrupt_LINE_is_counted_as_unattested_not_skipped(tmp_path: Path) -> None:
    """A line that cannot be parsed certainly does not carry provenance;
    skipping it made it invisible to the honesty counter."""
    p = tmp_path / "history_a.jsonl"
    p.write_text(
        json.dumps({"date": "2026-07-01", "nav_cents": 1, "attested_by": "x"}) + "\nNOT JSON\n"
    )
    assert unattested_row_count(p) == 1


# --- BLAST RADIUS: one bad legacy line killed the writer for EVERY arm ------


def test_a_corrupt_legacy_row_does_not_take_down_the_whole_writer(tmp_path: Path) -> None:
    """kimi, unprompted, and the highest-blast-radius finding in the review:
    only `json.loads` was wrapped, so a legacy line with a missing `date` key or
    a non-numeric `nav_cents` raised KeyError/ValueError out of `append_nav_point`
    — killing the daily writer mid-loop, so NO arm got a NAV row that day and
    every return series gained a gap.

    A row that cannot be understood must be dropped with a warning, exactly
    like an unparseable one.
    """
    p = tmp_path / "history_a.jsonl"
    p.write_text(
        json.dumps({"nav_cents": 1_000_000})
        + "\n"  # no "date"
        + json.dumps({"date": "2026-07-02", "nav_cents": "abc"})
        + "\n"  # unparseable nav
        + json.dumps({"date": "2026-07-03", "nav_cents": 1_000_000})
        + "\n"  # fine
    )
    append_nav_point(p, "2026-07-06", 1_010_000, attested_by="orders=1;last=2026-07-06")
    rows = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    assert [r["date"] for r in rows] == ["2026-07-03", "2026-07-06"]


def test_an_unreadable_history_REFUSES_rather_than_silently_restarting(tmp_path: Path) -> None:
    """The other half: if the existing history cannot be read at all, writing a
    fresh single-row file would DESTROY the series while looking like a normal
    day. Refuse instead."""
    p = tmp_path / "history_a.jsonl"
    p.write_bytes(b"\xff\xfe garbage\n")
    with pytest.raises(HistoryUnreadableError):
        append_nav_point(p, "2026-07-06", 1_010_000, attested_by="orders=1;last=2026-07-06")
    assert p.read_bytes() == b"\xff\xfe garbage\n", "the original must survive the refusal"
