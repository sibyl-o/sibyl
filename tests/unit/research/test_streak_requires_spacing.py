"""#2006 — the promotion streak counts ROUNDS; ADR-005 claims WEEKS.

`_consecutive_lead_streak` counted distinct `round_at` values with no
elapsed-time check, so the "≥4 consecutive weeks of sustained out-performance"
bar was enforced entirely by the systemd timer's cadence. Four
`tournament_round.py --all-active` runs in one morning satisfied a month-long
gate.

The panel split 5/2 toward redocumenting this to "rounds". The minority is
right, for a reason the majority's "nothing exploits it" framing misses: this
is not an attack surface, it is a tripwire against self-deception, and the
realistic trigger is benign — a missed weekly cron, then a hand-run catch-up
round, and the streak credits two "weeks" for one week's evidence.

The spacing IS the statistical content: four rounds in one morning are four
correlated draws from one regime; four weekly rounds are four semi-independent
observations. Renaming the gate to "rounds" would edit the spec to match the
bug.

Enforced at the READ side, not the writer: replay, backfill and corrected
results must stay recordable. Promotion policy belongs at the gate.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from sibyl.research.tournament import Tournament

_BASE = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def tourney(tmp_path):
    # Explicit bar. The base class used to default to 0.139 — v7's
    # pre-ADR-028 rank IC — so this suite silently inherited a retired
    # production measurement as its threshold. The rounds below score 0.99,
    # so the exact value is irrelevant here; what matters is that the bar a
    # test asserts against is visible in the test.
    t = Tournament(domain="equities", state_path=tmp_path / "s.json", baseline_ic=0.10)
    t.state.challengers["cand"] = {"name": "cand", "parent_model_id": "equities_v7", "active": True}
    return t


def _add_round(t, *, at: datetime, ic: float, name: str = "cand") -> None:
    t.state.rounds.append(
        {
            "challenger_name": name,
            "round_at": at.isoformat(),
            "ic": ic,
            "n_observations": 100,
            "n_tickers": 20,
        }
    )


def _winning(t, offsets_days: list[float]) -> int:
    """Add a clearly-leading round at each offset, then read the streak."""
    for d in offsets_days:
        _add_round(t, at=_BASE - timedelta(days=d), ic=0.99)
    return t._consecutive_lead_streak("cand")


# ── the two cases the panel named ─────────────────────────────────


def test_four_rounds_in_one_morning_is_a_streak_of_one(tourney):
    """THE BUG. Four runs minutes apart used to read as four consecutive weeks."""
    for minutes in (0, 7, 19, 34):
        _add_round(tourney, at=_BASE - timedelta(minutes=minutes), ic=0.99)
    assert tourney._consecutive_lead_streak("cand") == 1


def test_four_weekly_rounds_is_a_streak_of_four(tourney):
    """The legitimate cadence must be unaffected."""
    assert _winning(tourney, [0, 7, 14, 21]) == 4


# ── boundary and jitter ───────────────────────────────────────────


def test_six_days_counts_and_five_does_not(tourney):
    """6, not 7: the timer jitters and DST moves an hour, so a strict 7 would
    reject genuinely-weekly rounds."""
    assert _winning(tourney, [0, 6]) == 2

    t2 = Tournament(
        domain="equities", state_path=tourney.state_path.parent / "b.json", baseline_ic=0.10
    )
    t2.state.challengers["cand"] = {"name": "cand", "active": True}
    for d in (0, 5):
        _add_round(t2, at=_BASE - timedelta(days=d), ic=0.99)
    assert t2._consecutive_lead_streak("cand") == 1


def test_a_catch_up_round_does_not_credit_two_weeks(tourney):
    """The realistic trigger: a missed cron, then a hand-run catch-up.

    Rounds land at day 0 and day 1 (the catch-up), then weekly before that.
    The pair must count once, not twice.
    """
    assert _winning(tourney, [0, 1, 8, 15]) == 3


def test_one_accidental_double_run_does_not_erase_the_history_behind_it(tourney):
    """Too-close rounds are SKIPPED, not treated as a break. Breaking would let
    a single stray re-run destroy weeks of legitimate streak."""
    assert _winning(tourney, [0, 7, 8, 14, 21]) == 4


# ── unplaceable timestamps fail closed ────────────────────────────


def test_an_unparseable_timestamp_does_not_count(tourney):
    """Refusing to credit a round we cannot place in time is the conservative
    direction for a promotion gate."""
    assert Tournament._rounds_are_spaced("not-a-date", _BASE.isoformat()) is False
    assert Tournament._rounds_are_spaced(_BASE.isoformat(), None) is False  # type: ignore[arg-type]


# ── policy NOT decided here ───────────────────────────────────────


def test_a_long_gap_still_counts(tourney):
    """Whether a SKIPPED week should RESET the streak is an ADR-005 policy call,
    deliberately not smuggled into this fix. A minimum-only rule leaves the
    prior behaviour untouched."""
    assert _winning(tourney, [0, 30, 60, 90]) == 4


# ── the sleeve override keeps its own semantics ───────────────────


def test_sleeve_boards_run_daily_by_design_and_are_not_collapsed(tmp_path):
    """PANEL-QUESTION-5, and my first cut got this WRONG.

    An earlier revision applied the 6-day minimum to sleeve boards too. Checked
    against live state: `sibyl-options-sleeves.timer` is Mon..Fri 22:15 UTC and
    `tournament_state_options.json` holds 293 rounds over 32 CONSECUTIVE dates.
    A 6-day minimum would have silently collapsed a legitimate 5-per-week board
    to roughly one counted round a week.
    """
    from sibyl.research.strategy_tournament import StrategyTournament

    assert StrategyTournament.MIN_ROUND_SPACING_DAYS == 0
    t = StrategyTournament(domain="options", state_path=tmp_path / "sleeve.json")
    t.state.challengers["sleeve"] = {"name": "sleeve", "active": True}
    for d in range(4):
        t.state.rounds.append(
            {
                "challenger_name": "sleeve",
                # DATE-only, as the real sleeve boards write it.
                "round_at": (date(2026, 8, 28) - timedelta(days=d)).isoformat(),
                "ic": 0.99,
                "n_observations": 100,
                "n_tickers": 20,
            }
        )
    assert t._consecutive_lead_streak("sleeve") == 4


def test_a_sleeve_board_cannot_double_count_one_day_anyway(tmp_path):
    """Why sleeves need no spacing rule: their `round_at` is a DATE, so two
    runs on one day land on ONE `rounds_by_at` key and collapse for free.

    That asymmetry is also WHY the bug existed only in the base class, whose
    domains stamp a sub-day timestamp.
    """
    from sibyl.research.strategy_tournament import StrategyTournament

    t = StrategyTournament(domain="options", state_path=tmp_path / "s2.json")
    t.state.challengers["sleeve"] = {"name": "sleeve", "active": True}
    for _ in range(4):
        t.state.rounds.append(
            {
                "challenger_name": "sleeve",
                "round_at": "2026-08-28",
                "ic": 0.99,
                "n_observations": 100,
                "n_tickers": 20,
            }
        )
    assert t._consecutive_lead_streak("sleeve") == 1


def test_disabling_the_rule_does_not_resurrect_the_unparseable_guard(tmp_path):
    """With the rule off, an odd stamp must not silently drop a round."""
    from sibyl.research.strategy_tournament import StrategyTournament

    assert StrategyTournament._rounds_are_spaced("not-a-date", "also-not") is True
    assert Tournament._rounds_are_spaced("not-a-date", "also-not") is False


# ── PANEL ROUND 1 (7/7): the laundering hole ──────────────────────


def test_a_losing_round_inside_the_window_still_breaks_the_streak(tourney):
    """THE DEFECT THE PANEL CAUGHT, 7/7, on the question I asked.

    The first cut skipped a too-close round BEFORE evaluating it, so a LOSING
    round sitting within the window of a counted win was never examined — it was
    laundered and the streak sailed past it. That made the gate LOOSER, the
    opposite of the point, and it was reachable via the SAME benign trigger the
    fix cites: a missed cron, then a catch-up round that happens to lose.
    """
    _add_round(tourney, at=_BASE, ic=0.99)  # today: win
    _add_round(tourney, at=_BASE - timedelta(days=2), ic=-0.99)  # catch-up: LOSS
    for d in (9, 16, 23):
        _add_round(tourney, at=_BASE - timedelta(days=d), ic=0.99)
    assert tourney._consecutive_lead_streak("cand") == 1, "the loss must break the streak"


def test_a_too_close_WIN_is_still_merely_uncounted(tourney):
    """The other half: spacing decides whether a WIN is fresh evidence, and must
    not destroy the legitimate history behind it."""
    _add_round(tourney, at=_BASE, ic=0.99)
    _add_round(tourney, at=_BASE - timedelta(days=2), ic=0.99)  # too close, a win
    for d in (9, 16):
        _add_round(tourney, at=_BASE - timedelta(days=d), ic=0.99)
    assert tourney._consecutive_lead_streak("cand") == 3


def test_a_naive_stamp_is_read_as_utc_not_refused(tourney):
    """Refusing a naive/aware MIX skipped a WIN and silently truncated a real
    streak. Every writer here stamps UTC, so assuming it is reading the data as
    written rather than guessing."""
    assert Tournament._rounds_are_spaced("2026-08-01T09:00:00", "2026-07-01T09:00:00+00:00") is True
    assert (
        Tournament._rounds_are_spaced("2026-08-01T09:00:00", "2026-07-31T09:00:00+00:00") is False
    )


def test_the_gap_threshold_does_not_depend_on_argument_order(tourney):
    """`timedelta.days` floors toward -inf, so abs() of a NEGATIVE delta rounded
    the wrong way — a 6.9-day gap read as 7 one way and 6 the other."""
    # 5.9 days is the discriminating case. Under `.days`: forward floors to 5
    # (rejects, correct); reversed floors to -6 and abs() lifts it to 6, which
    # PASSES a 5.9-day gap. 6.9 days looks symmetric under both and proves
    # nothing — the first version of this test used it and caught nothing.
    a, b = "2026-08-07T00:00:00+00:00", "2026-08-01T02:24:00+00:00"  # 5.9 days
    assert Tournament._rounds_are_spaced(a, b) is False
    assert Tournament._rounds_are_spaced(b, a) is False
    assert Tournament._rounds_are_spaced(a, b) == Tournament._rounds_are_spaced(b, a)
